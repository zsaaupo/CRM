from decimal import localcontext

from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Trim, Upper
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied

from audit_log.services.services import bulk_create_with_audit
from common.csv_files import MAX_CSV_ERRORS, read_csv_rows
from common.serializers import AUDIT_FIELDS, CatalogSerializer
from common.views import RecordInUse
from inventory.models import Currency
from .services.attendance import ATTENDANCE_OPTIONAL_COLUMNS, ATTENDANCE_REQUIRED_COLUMNS, classify_attendance
from .models import (
    Attendance, AttendancePolicy, Department, Designation, Employee, EmployeeAttendanceStatus, EmployeeLoan,
    EmployeeScheduleAssignment, EmployeeCompensation, EmployeeStatus, EmploymentType, Holiday, HRMLookup,
    LeaveRequest, LeaveType, LoanInstallment, PayrollAdjustment, PayrollDeductionRule, Payslip, SalaryComponent,
    SalaryStructure, SalaryStructureLine, WorkSchedule,
)
from .services.payroll import money, round_money
from .permissions import PAYROLL_DETAIL, REVIEW_LEAVE_PERMISSION, check_employee_user_link
from .services.promotions import create_opening_designation, with_effective_designation
from .services import check_basic_salary_line_removal, lock_salary_record


LOOKUP_FIELDS = ['id', 'code', 'name', 'description', 'is_active', *AUDIT_FIELDS[1:]]


class HRMLookupSerializer(CatalogSerializer):
    def validate_code(self, value):
        if issubclass(self.Meta.model, HRMLookup):
            value = value.strip().lower()
        if self.instance and value != self.instance.code:
            raise serializers.ValidationError('The code cannot be changed after creation.')
        return value


class DepartmentSerializer(HRMLookupSerializer):
    class Meta:
        model = Department
        fields = LOOKUP_FIELDS
        read_only_fields = AUDIT_FIELDS


class DesignationSerializer(HRMLookupSerializer):
    class Meta:
        model = Designation
        fields = LOOKUP_FIELDS
        read_only_fields = AUDIT_FIELDS


class EmploymentTypeSerializer(HRMLookupSerializer):
    class Meta:
        model = EmploymentType
        fields = LOOKUP_FIELDS
        read_only_fields = AUDIT_FIELDS


class EmployeeStatusSerializer(HRMLookupSerializer):
    class Meta:
        model = EmployeeStatus
        fields = LOOKUP_FIELDS
        read_only_fields = AUDIT_FIELDS


class EmployeeSerializer(CatalogSerializer):
    image = serializers.ImageField(required=False, allow_null=True)
    employment_type = serializers.SlugRelatedField(
        slug_field='code', queryset=EmploymentType.objects.all(), required=False)
    status = serializers.SlugRelatedField(
        slug_field='code', queryset=EmployeeStatus.objects.all(), required=False)
    department_name = serializers.CharField(source='department.name', read_only=True, default=None)
    designation_name = serializers.CharField(source='designation.name', read_only=True, default=None)
    employment_type_name = serializers.CharField(source='employment_type.name', read_only=True)
    status_name = serializers.CharField(source='status.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.instance, Employee) and self.instance.reports_to_id:
            # Preserve the existing historical manager during full form updates;
            # other archived employees cannot be assigned.
            fields['reports_to'].queryset = Employee.all_objects.filter(
                Q(is_archived=False) | Q(pk=self.instance.reports_to_id))
        return fields

    def validate_employee_code(self, value):
        return value.strip().upper()

    def validate_work_email(self, value):
        return value.strip().lower()

    def validate_user(self, value):
        request = self.context.get('request')
        check_employee_user_link(request.user if request else None, self.instance, value)
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if hasattr(instance, 'effective_designation_id'):
            data['designation'] = instance.effective_designation_id
            data['designation_name'] = instance.effective_designation_name
        return data

    @transaction.atomic
    def create(self, validated_data):
        employee = super().create(validated_data)
        request = self.context.get('request')
        create_opening_designation(employee, request.user if request else None)
        return employee

    @transaction.atomic
    def update(self, instance, validated_data):
        # Claim the row before reloading it, including on SQLite. A stale update
        # must never save is_archived=False over a concurrent archive.
        if not Employee.objects.filter(pk=instance.pk).update(updated_at=F('updated_at')):
            raise NotFound('Employee not found.')
        self.instance = with_effective_designation(Employee.objects).get(pk=instance.pk)
        if 'designation' in validated_data:
            designation = validated_data.pop('designation')
            if (designation.pk if designation else None) != self.instance.effective_designation_id:
                raise serializers.ValidationError({'designation': 'Record designation changes through Promotions.'})
        if 'user' in validated_data:
            self.validate_user(validated_data['user'])
        updated = super().update(self.instance, self.validate(validated_data))
        return with_effective_designation(Employee.objects).get(pk=updated.pk)

    class Meta:
        model = Employee
        fields = [
            'id', 'employee_code', 'full_name', 'image', 'work_email', 'work_phone',
            'department', 'department_name', 'designation', 'designation_name',
            'employment_type', 'employment_type_name', 'status', 'status_name',
            'joining_date', 'leaving_date', 'reports_to', 'workplace', 'warehouse', 'warehouse_name', 'user',
            'is_archived', 'archived_at', 'archived_by', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'is_archived', 'archived_at', 'archived_by']


class EmployeeDetailSerializer(EmployeeSerializer):
    reports_to_name = serializers.SerializerMethodField()
    user_username = serializers.CharField(source='user.username', read_only=True, default=None)

    def get_reports_to_name(self, obj):
        if obj.reports_to_id is None:
            return None
        # Historical manager references must not disclose archived employee data.
        return Employee.objects.filter(pk=obj.reports_to_id).values_list('full_name', flat=True).first()

    class Meta(EmployeeSerializer.Meta):
        fields = [*EmployeeSerializer.Meta.fields, 'reports_to_name', 'user_username']


class EmployeeFilterSerializer(serializers.Serializer):
    department = serializers.IntegerField(min_value=1, required=False)
    designation = serializers.IntegerField(min_value=1, required=False)
    warehouse = serializers.IntegerField(min_value=1, required=False)
    employment_type = serializers.CharField(required=False)
    status = serializers.CharField(required=False)


class WorkScheduleSerializer(HRMLookupSerializer):
    class Meta:
        model = WorkSchedule
        fields = [*LOOKUP_FIELDS, 'working_days', 'start_time', 'end_time', 'break_minutes', 'grace_minutes']
        read_only_fields = AUDIT_FIELDS


class EmployeeAttendanceStatusSerializer(HRMLookupSerializer):
    class Meta:
        model = EmployeeAttendanceStatus
        fields = LOOKUP_FIELDS
        read_only_fields = AUDIT_FIELDS


class EmployeeRecordSerializer(CatalogSerializer):
    employee = serializers.PrimaryKeyRelatedField(queryset=Employee.objects.all())
    employee_name = serializers.SerializerMethodField()

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.instance, self.Meta.model):
            fields['employee'].queryset = Employee.all_objects.filter(
                Q(is_archived=False) | Q(pk=self.instance.employee_id))
        return fields

    def get_employee_name(self, obj):
        return None if obj.employee.is_archived else obj.employee.full_name

    def lock_employee(self, employee_id, *, allow_archived=False):
        employees = Employee.all_objects if allow_archived else Employee.objects
        # Claim a write lock on SQLite too. Employee-scoped validation runs after this lock.
        if not employees.filter(pk=employee_id).update(updated_at=F('updated_at')):
            raise serializers.ValidationError({'employee': ['Choose an employee who is not archived.']})

    def validate_for_save(self, attrs):
        previous_id = self.instance.employee_id if self.instance else None
        employee_id = attrs['employee'].pk if 'employee' in attrs else previous_id
        self.lock_employee(employee_id, allow_archived=employee_id == previous_id)
        return self.validate(attrs)

    @transaction.atomic
    def create(self, validated_data):
        return super().create(self.validate_for_save(validated_data))

    @transaction.atomic
    def update(self, instance, validated_data):
        rows = self.Meta.model.objects.filter(pk=instance.pk)
        if not rows.update(updated_at=F('updated_at')):
            raise NotFound('Record not found.')
        self.instance = rows.get()
        return super().update(self.instance, self.validate_for_save(validated_data))


class EmployeeScheduleAssignmentSerializer(EmployeeRecordSerializer):
    schedule_name = serializers.CharField(source='schedule.name', read_only=True)

    class Meta:
        model = EmployeeScheduleAssignment
        fields = ['id', 'employee', 'employee_name', 'schedule', 'schedule_name', 'effective_from', 'effective_to',
                  *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class HolidaySerializer(CatalogSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)

    class Meta:
        model = Holiday
        fields = ['id', 'name', 'date', 'warehouse', 'warehouse_name', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS
        # Model validation handles both scoped uniqueness constraints and omitted warehouses.
        validators = []


class AttendanceSerializer(EmployeeRecordSerializer):
    status = serializers.SlugRelatedField(slug_field='code', queryset=EmployeeAttendanceStatus.objects.all(),
                                          required=False)
    status_name = serializers.CharField(source='status.name', read_only=True)
    punctuality = serializers.SerializerMethodField()

    def get_punctuality(self, row):
        if row.is_late is not None:
            return 'Late' if row.is_late else 'On time'
        return None

    class Meta:
        model = Attendance
        fields = ['id', 'employee', 'employee_name', 'work_date', 'check_in', 'check_out', 'status', 'status_name',
                  'notes', 'scheduled_start', 'scheduled_end', 'schedule_snapshot', 'is_late', 'punctuality', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'scheduled_start', 'scheduled_end', 'schedule_snapshot', 'is_late']
        # Keep the model's work date default and validate uniqueness against the merged record.
        validators = []


class AttendanceDateFilterSerializer(serializers.Serializer):
    from_date = serializers.DateField(required=False)
    to_date = serializers.DateField(required=False)

    def validate(self, attrs):
        if 'from_date' in attrs and 'to_date' in attrs and attrs['to_date'] < attrs['from_date']:
            raise serializers.ValidationError({'to_date': 'The end date cannot be before the start date.'})
        return attrs


class AttendancePolicySerializer(CatalogSerializer):
    penalty_leave_type_name = serializers.CharField(source='penalty_leave_type.name', read_only=True, default=None)
    deduction_basis_name = serializers.CharField(source='get_deduction_basis_display', read_only=True)
    deduction_divisor_name = serializers.CharField(source='get_deduction_divisor_display', read_only=True)

    def validate_effective_from(self, value):
        if self.instance and value != self.instance.effective_from:
            raise serializers.ValidationError('Create a new policy to change the effective month.')
        return value

    class Meta:
        model = AttendancePolicy
        fields = ['id', 'effective_from', 'start_time', 'end_time', 'working_days', 'grace_minutes',
                  'monthly_late_allowance', 'late_marks_per_leave_day', 'early_leave_threshold_minutes',
                  'penalty_leave_type', 'penalty_leave_type_name', 'deduction_basis', 'deduction_basis_name',
                  'deduction_divisor', 'deduction_divisor_name', 'deduct_absences', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class AttendanceFilterSerializer(AttendanceDateFilterSerializer):
    employee = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    status = serializers.SlugField(max_length=32, required=False)


class EmployeeScheduleAssignmentFilterSerializer(AttendanceDateFilterSerializer):
    employee = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    schedule = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)


class HolidayFilterSerializer(AttendanceDateFilterSerializer):
    warehouse = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)


class LeaveTypeSerializer(HRMLookupSerializer):
    class Meta:
        model = LeaveType
        fields = [*LOOKUP_FIELDS, 'is_paid', 'annual_quota_days', 'carry_forward_limit_days']
        read_only_fields = AUDIT_FIELDS


class LeaveRequestSerializer(CatalogSerializer):
    employee = serializers.PrimaryKeyRelatedField(queryset=Employee.objects.all(), required=False)
    employee_name = serializers.SerializerMethodField()
    leave_type = serializers.PrimaryKeyRelatedField(queryset=LeaveType.objects.filter(is_active=True))
    leave_type_name = serializers.CharField(source='leave_type.name', read_only=True)
    status_name = serializers.CharField(source='get_status_display', read_only=True)

    def get_employee_name(self, obj):
        return None if obj.employee.is_archived else obj.employee.full_name

    def validate(self, attrs):
        user = self.context['request'].user
        linked = Employee.objects.filter(user_id=user.pk)
        employee = attrs.get('employee')
        if not user.has_perm(REVIEW_LEAVE_PERMISSION):
            if employee is not None and not linked.filter(pk=employee.pk).exists():
                raise PermissionDenied('You can only apply for your own leave.')
            employee = linked.first()
            if employee is None:
                raise PermissionDenied('Your login must be linked to an employee to apply for leave.')
        elif employee is None:
            employee = linked.first()
            if employee is None:
                raise serializers.ValidationError({'employee': 'Choose the employee applying for leave.'})
        attrs['employee'] = employee
        return super().validate(attrs)

    @transaction.atomic
    def create(self, validated_data):
        employee = Employee.objects.filter(pk=validated_data['employee'].pk)
        user = self.context['request'].user
        if not user.has_perm(REVIEW_LEAVE_PERMISSION):
            employee = employee.filter(user_id=user.pk)
        if not employee.update(updated_at=F('updated_at')):
            raise serializers.ValidationError({'employee': 'This employee is no longer available for this request.'})
        return super().create(validated_data)

    class Meta:
        model = LeaveRequest
        fields = ['id', 'employee', 'employee_name', 'leave_type', 'leave_type_name', 'start_date', 'end_date',
                  'reason', 'status', 'status_name', 'reviewed_by', 'reviewed_at', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'status', 'reviewed_by', 'reviewed_at']


class LeaveReviewSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[LeaveRequest.Status.APPROVED, LeaveRequest.Status.REJECTED])


class LeaveRequestFilterSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=LeaveRequest.Status.choices, required=False)


class SalaryComponentSerializer(HRMLookupSerializer):
    type_name = serializers.CharField(source='get_type_display', read_only=True)

    @transaction.atomic
    def update(self, instance, validated_data):
        self.instance = lock_salary_record(SalaryComponent, instance.pk)
        return super().update(self.instance, self.validate(validated_data))

    class Meta:
        model = SalaryComponent
        fields = [*LOOKUP_FIELDS, 'type', 'type_name', 'category']
        read_only_fields = AUDIT_FIELDS


class SalaryStructureSerializer(HRMLookupSerializer):
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())

    @transaction.atomic
    def update(self, instance, validated_data):
        self.instance = instance = lock_salary_record(SalaryStructure, instance.pk)
        currency = validated_data.get('currency')
        if currency and currency.code != instance.currency_id:
            if instance.employee_assignments.exists() or instance.lines.filter(
                calculation_method=SalaryStructureLine.CalculationMethod.FIXED,
            ).exists():
                raise RecordInUse('This structure currency is in use by fixed amounts or compensation assignments.')
        return super().update(instance, self.validate(validated_data))

    class Meta:
        model = SalaryStructure
        fields = [*LOOKUP_FIELDS, 'currency']
        read_only_fields = AUDIT_FIELDS


class SalaryStructureLineSerializer(CatalogSerializer):
    salary_structure_name = serializers.CharField(source='salary_structure.name', read_only=True)
    component_name = serializers.CharField(source='component.name', read_only=True)
    calculation_method_name = serializers.CharField(source='get_calculation_method_display', read_only=True)

    def validate_for_save(self, attrs):
        instance = self.instance
        structure_id = attrs['salary_structure'].pk if 'salary_structure' in attrs else instance.salary_structure_id
        previous_id = instance.salary_structure_id if instance else structure_id
        structures = {pk: lock_salary_record(SalaryStructure, pk) for pk in sorted({structure_id, previous_id})}

        component_id = attrs['component'].pk if 'component' in attrs else instance.component_id
        lock_salary_record(SalaryComponent, component_id)
        if instance:
            method = attrs.get('calculation_method', instance.calculation_method)
            if structure_id != previous_id or method != instance.calculation_method:
                check_basic_salary_line_removal(instance)
            if (method == SalaryStructureLine.CalculationMethod.FIXED and 'fixed_amount' not in attrs
                    and structures[structure_id].currency_id != structures[previous_id].currency_id):
                raise serializers.ValidationError({'fixed_amount': 'Enter the fixed amount in the new structure currency.'})
        return self.validate(attrs)

    @transaction.atomic
    def create(self, validated_data):
        return super().create(self.validate_for_save(validated_data))

    @transaction.atomic
    def update(self, instance, validated_data):
        self.instance = lock_salary_record(SalaryStructureLine, instance.pk)
        return super().update(self.instance, self.validate_for_save(validated_data))

    class Meta:
        model = SalaryStructureLine
        fields = ['id', 'salary_structure', 'salary_structure_name', 'component', 'component_name',
                  'calculation_method', 'calculation_method_name', 'fixed_amount', 'percentage', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class EmployeeCompensationSerializer(EmployeeRecordSerializer):
    salary_structure_name = serializers.CharField(source='salary_structure.name', read_only=True)
    currency = serializers.CharField(source='salary_structure.currency_id', read_only=True)

    def validate_for_save(self, attrs):
        instance = self.instance
        structure_id = attrs['salary_structure'].pk if 'salary_structure' in attrs else instance.salary_structure_id
        structure = lock_salary_record(SalaryStructure, structure_id)
        if (instance and structure_id != instance.salary_structure_id and 'basic_salary' not in attrs
                and structure.currency_id != instance.salary_structure.currency_id):
            raise serializers.ValidationError({'basic_salary': 'Enter the basic salary in the new structure currency.'})
        return super().validate_for_save(attrs)

    class Meta:
        model = EmployeeCompensation
        fields = ['id', 'employee', 'employee_name', 'salary_structure', 'salary_structure_name', 'currency',
                  'basic_salary', 'effective_from', 'effective_to', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class SalaryStructureLineFilterSerializer(serializers.Serializer):
    salary_structure = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    component = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)


class EmployeeCompensationFilterSerializer(AttendanceDateFilterSerializer):
    employee = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    salary_structure = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)


# ==============================================================================
# Attendance CSV Import (merged from attendance_import.py)
# ==============================================================================

def _attendance_row_data(row, employee_ids):
    employee_id = employee_ids.get(row['employee_code'].upper())
    if employee_id is None:
        raise serializers.ValidationError({'employee_code': ['Enter the code of a current employee.']})
    data = {'employee': employee_id, 'work_date': row['work_date']}
    data.update({column: row[column] for column in ATTENDANCE_OPTIONAL_COLUMNS if row.get(column)})
    serializer = AttendanceSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


class AttendanceCSVImportSerializer(serializers.Serializer):
    file = serializers.FileField(write_only=True)

    def validate_file(self, upload):
        return read_csv_rows(upload, ATTENDANCE_REQUIRED_COLUMNS, optional=ATTENDANCE_OPTIONAL_COLUMNS, row_label='attendance')

    @transaction.atomic
    def create(self, validated_data):
        rows = validated_data['file']
        actor = validated_data['actor'].get_username()
        codes = {row['employee_code'].upper() for _, row in rows if row['employee_code']}
        employees = Employee.objects.annotate(csv_code=Upper(Trim('employee_code'))).filter(csv_code__in=codes)
        # Use the same employee lock as manual attendance writes, including on SQLite.
        employees.update(updated_at=F('updated_at'))
        employee_ids = dict(employees.values_list('csv_code', 'pk'))
        records, errors, seen = [], [], {}
        for line, row in rows:
            try:
                data = _attendance_row_data(row, employee_ids)
                key = (data['employee'].pk, data['work_date'])
                if key in seen:
                    raise serializers.ValidationError({
                        'work_date': [f'This employee and work date are already listed on row {seen[key]}.'],
                    })
            except serializers.ValidationError as exc:
                details = ' '.join(f'{field.replace("_", " ")}: {" ".join(messages)}'
                                   for field, messages in exc.detail.items())
                errors.append(f'Row {line}: {details}')
                if len(errors) == MAX_CSV_ERRORS:
                    break
            else:
                seen[key] = line
                records.append(Attendance(**data, create_by=actor, modified_by=actor))
        if errors:
            raise serializers.ValidationError({'file': errors})
        for record in records:
            classify_attendance(record)
        bulk_create_with_audit(Attendance.objects, records)
        return {'imported_count': len(records)}


# ==============================================================================
# Payroll Inputs (merged from payroll_inputs.py)
# ==============================================================================

class PayrollAdjustmentSerializer(CatalogSerializer):
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    amount = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    component_name = serializers.CharField(source='component.name', read_only=True)
    source_name = serializers.CharField(source='get_source_display', read_only=True)
    status_name = serializers.CharField(source='get_status_display', read_only=True)
    reviewed_by = serializers.SlugRelatedField(slug_field='username', read_only=True)
    is_locked = serializers.SerializerMethodField()

    def get_is_locked(self, record):
        return record.status != PayrollAdjustment.Status.DRAFT

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get('request')
        if not request or not request.user.has_perms(PAYROLL_DETAIL):
            fields['correction_of'].queryset = Payslip.objects.none()
        return fields

    def validate(self, attrs):
        source = attrs.get('source', getattr(self.instance, 'source', PayrollAdjustment.Source.MANUAL))
        if source == PayrollAdjustment.Source.OVERTIME:
            keys = ('overtime_minutes', 'hourly_rate', 'multiplier')
            values = [attrs.get(key, getattr(self.instance, key, None)) for key in keys]
            if not all(values):
                raise serializers.ValidationError({'overtime_minutes': 'Enter minutes, hourly rate, and multiplier.'})
            minutes, hourly_rate, multiplier = values
            with localcontext() as ctx:
                ctx.prec = 50
                attrs['amount'] = self.fields['amount'].run_validation(round_money(minutes * hourly_rate * multiplier / 60))
        if attrs.get('amount', getattr(self.instance, 'amount', None)) is None:
            raise serializers.ValidationError({'amount': 'Enter an amount.'})
        return super().validate(attrs)

    class Meta:
        model = PayrollAdjustment
        fields = ['id', 'employee', 'employee_name', 'currency', 'component', 'component_name', 'effective_on',
                  'source', 'source_name', 'amount', 'reason', 'overtime_minutes', 'hourly_rate', 'multiplier',
                  'correction_of', 'status', 'status_name', 'is_locked', 'reviewed_by', 'reviewed_at', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'status', 'reviewed_at']


class PayrollDeductionRuleSerializer(CatalogSerializer):
    salary_structure_name = serializers.CharField(source='salary_structure.name', read_only=True)
    component_name = serializers.CharField(source='component.name', read_only=True)
    method_name = serializers.CharField(source='get_method_display', read_only=True)

    class Meta:
        model = PayrollDeductionRule
        fields = ['id', 'salary_structure', 'salary_structure_name', 'component', 'component_name', 'method',
                  'method_name', 'value', 'effective_from', 'effective_to', 'reference', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class EmployeeLoanSerializer(CatalogSerializer):
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    balance = serializers.SerializerMethodField()

    def get_balance(self, loan):
        return money(loan.principal - sum(row.amount for row in loan.installments.all() if row.recovered_line_id))

    class Meta:
        model = EmployeeLoan
        fields = ['id', 'employee', 'employee_name', 'currency', 'reference', 'principal', 'balance', 'disbursed_on',
                  'notes', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class LoanInstallmentSerializer(CatalogSerializer):
    loan_reference = serializers.CharField(source='loan.reference', read_only=True)
    currency = serializers.CharField(source='loan.currency_id', read_only=True)
    recovered = serializers.SerializerMethodField()

    def validate_month(self, value):
        if value.day != 1:
            raise serializers.ValidationError('Use the first day of the payroll month.')
        return value

    def get_recovered(self, row):
        return row.recovered_line_id is not None

    class Meta:
        model = LoanInstallment
        fields = ['id', 'loan', 'loan_reference', 'currency', 'month', 'amount', 'recovered', 'recovered_at', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'recovered_at']
