from collections import defaultdict
import csv
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Case, Exists, F, OuterRef, Q, Value, When
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView, RetrieveAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from audit_log.services.services import record_activity
from common.error_response import error_response
from common.serializers import AUDIT_FIELDS
from common.views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, RecordInUse,
)
from inventory.models import Currency
from report.rendering import render_pdf
from report.views import PDFRenderer
from warehouse.models import WareHouse

from .services.attendance import attendance_csv_template
from .services.leave_balances import ANNUAL, CARRY, BalancePlan, prepare_leave_balances
from .models import (
    Attendance, AttendancePolicy, Department, Designation, Employee, EmployeeAttendanceStatus,
    EmployeeCompensation, EmployeeDesignationChange, EmployeeLoan, EmployeeScheduleAssignment, EmployeeStatus,
    EmploymentType, Holiday, LeaveBalance, LeaveRequest, LeaveType, LoanInstallment, Notice, PayrollAdjustment,
    PayrollDeductionRule, PayrollEvent, PayrollPeriod, PayrollRun, Payslip, PayslipLine, SalaryComponent,
    SalaryPayment, SalaryStructure, SalaryStructureLine, WorkSchedule,
)
from .services.payroll import (
    FINALIZED, RECALCULABLE, RUN_ACTIONS, PayrollBlocked, PayrollConflict, create_payment, money, payments_by_slip,
    payslip_document, preview_payroll, resolve_payment, save_payroll, transition_run,
)
from .permissions import (
    ADD_LEAVE_PERMISSION, ALLOCATE_LEAVE_BALANCES, CORRECT_PROMOTIONS, NOTICE_BOARD_PERMISSIONS,
    NOTICE_PUBLISH_PERMISSIONS, NOTICE_REMOVE_PERMISSIONS, PAYROLL_APPROVE, PAYROLL_CALCULATE, PAYROLL_DETAIL,
    PAYROLL_PAYMENT_VIEW, PAYROLL_PAYMENT_WRITE, PAYROLL_REVIEW, PAYROLL_REVIEW_ADJUSTMENT, RECORD_PROMOTIONS,
    REVIEW_LEAVE_PERMISSION, VIEW_ALL_LEAVE_BALANCES, VIEW_LEAVE_BALANCE, VIEW_LEAVE_PERMISSION,
    VIEW_NOTICE_PERMISSION, VIEW_PROMOTIONS, can_view_leave_balances, can_view_notices, leave_requests_for_user,
)
from .services.promotions import (
    HISTORY, DesignationConflict, business_date, correct_designation_change, eligible_employees,
    record_designation_change, valid_history_dates, with_effective_designation, with_previous_designation,
)
from .serializers import (
    AttendanceCSVImportSerializer, AttendanceFilterSerializer, AttendancePolicySerializer, AttendanceSerializer,
    DepartmentSerializer, DesignationSerializer, EmployeeAttendanceStatusSerializer, EmployeeCompensationFilterSerializer,
    EmployeeCompensationSerializer, EmployeeDetailSerializer, EmployeeFilterSerializer, EmployeeLoanSerializer,
    EmployeeScheduleAssignmentFilterSerializer, EmployeeScheduleAssignmentSerializer, EmployeeSerializer,
    EmployeeStatusSerializer, EmploymentTypeSerializer, HolidayFilterSerializer, HolidaySerializer,
    LeaveRequestFilterSerializer, LeaveRequestSerializer, LeaveReviewSerializer, LeaveTypeSerializer,
    LoanInstallmentSerializer, PayrollAdjustmentSerializer, PayrollDeductionRuleSerializer, SalaryComponentSerializer,
    SalaryStructureLineFilterSerializer, SalaryStructureLineSerializer, SalaryStructureSerializer,
    WorkScheduleSerializer,
)
from .services import LeaveAlreadyReviewed, check_basic_salary_line_removal, lock_salary_record, review_leave_request


# ==============================================================================
# Shared Mixins & Helpers
# ==============================================================================

def _is_lock_error(exc):
    return isinstance(exc, OperationalError) and any(word in str(exc).lower() for word in ('locked', 'deadlock'))


class HRMLookupQuerysetMixin:
    search_fields = ['code', 'name', 'description']


class QueryParamFilterMixin:
    filter_serializer_class = None

    def parse_query_params(self):
        filters = self.filter_serializer_class(data=self.request.query_params.dict())
        filters.is_valid(raise_exception=True)
        return filters.validated_data

    def apply_query_filters(self, queryset):
        return queryset.filter(**self.parse_query_params())

    def get_queryset(self):
        return self.apply_query_filters(super().get_queryset())


@method_decorator(never_cache, name='dispatch')
class HRMFormOptionsAPIView(BaseAPIMixin, APIView):
    model = None
    http_method_names = ['get', 'head', 'options']

    @property
    def required_permissions(self):
        opts = self.model._meta
        actions = ('view', 'change') if 'pk' in self.kwargs else ('add',)
        return tuple(f'{opts.app_label}.{action}_{opts.model_name}' for action in actions)

    def get(self, request, pk=None):
        record = get_object_or_404(self.model, pk=pk) if pk is not None else None
        return Response(self.get_options(record))

    @staticmethod
    def employee_choices(record):
        employees = Employee.objects.order_by('full_name', 'pk').values_list('pk', 'full_name', 'employee_code')
        choices = [{'value': pk, 'label': f'{name} ({code})'} for pk, name, code in employees]
        if record and not any(choice['value'] == record.employee_id for choice in choices):
            choices.append({'value': record.employee_id, 'label': 'Archived employee (existing)'})
        return choices


# ==============================================================================
# Core Lookups & Employees
# ==============================================================================

class DepartmentResource(HRMLookupQuerysetMixin):
    serializer_class = DepartmentSerializer
    queryset = Department.objects.all()


class DepartmentListCreateAPIView(DepartmentResource, BaseListCreateAPIView):
    response_key = 'department'


class DepartmentListAPIView(DepartmentResource, BaseListAPIView):
    pass


class DepartmentDetailAPIView(DepartmentResource, BaseDetailAPIView):
    pass


class DepartmentUpdateAPIView(DepartmentResource, BaseUpdateAPIView):
    pass


class DesignationResource(HRMLookupQuerysetMixin):
    serializer_class = DesignationSerializer
    queryset = Designation.objects.all()


class DesignationListCreateAPIView(DesignationResource, BaseListCreateAPIView):
    response_key = 'designation'


class DesignationListAPIView(DesignationResource, BaseListAPIView):
    pass


class DesignationDetailAPIView(DesignationResource, BaseDetailAPIView):
    pass


class DesignationUpdateAPIView(DesignationResource, BaseUpdateAPIView):
    pass


class EmploymentTypeResource(HRMLookupQuerysetMixin):
    serializer_class = EmploymentTypeSerializer
    queryset = EmploymentType.objects.all()


class EmploymentTypeListCreateAPIView(EmploymentTypeResource, BaseListCreateAPIView):
    response_key = 'employment_type'


class EmploymentTypeListAPIView(EmploymentTypeResource, BaseListAPIView):
    pass


class EmploymentTypeDetailAPIView(EmploymentTypeResource, BaseDetailAPIView):
    pass


class EmploymentTypeUpdateAPIView(EmploymentTypeResource, BaseUpdateAPIView):
    pass


class EmployeeStatusResource(HRMLookupQuerysetMixin):
    serializer_class = EmployeeStatusSerializer
    queryset = EmployeeStatus.objects.all()


class EmployeeStatusListCreateAPIView(EmployeeStatusResource, BaseListCreateAPIView):
    response_key = 'employee_status'


class EmployeeStatusListAPIView(EmployeeStatusResource, BaseListAPIView):
    pass


class EmployeeStatusDetailAPIView(EmployeeStatusResource, BaseDetailAPIView):
    pass


class EmployeeStatusUpdateAPIView(EmployeeStatusResource, BaseUpdateAPIView):
    pass


class EmployeeQuerysetMixin:
    search_fields = ['employee_code', 'full_name', 'work_email', 'work_phone', 'department__name', 'effective_designation_name']
    ordering = ['full_name', 'pk']

    def get_queryset(self):
        self.queryset = with_effective_designation(type(self).queryset)
        queryset = super().get_queryset()
        filters = EmployeeFilterSerializer(data=self.request.query_params.dict())
        filters.is_valid(raise_exception=True)
        values = filters.validated_data
        if 'designation' in values:
            values['effective_designation_id'] = values.pop('designation')
        return queryset.filter(**values)


def employee_queryset():
    return Employee.objects.select_related('department', 'designation', 'employment_type', 'status', 'warehouse', 'user')


class EmployeeListCreateAPIView(EmployeeQuerysetMixin, BaseListCreateAPIView):
    serializer_class = EmployeeSerializer
    queryset = employee_queryset()
    response_key = 'employee'


class EmployeeListAPIView(EmployeeQuerysetMixin, BaseListAPIView):
    serializer_class = EmployeeSerializer
    queryset = employee_queryset()


class EmployeeDetailAPIView(EmployeeQuerysetMixin, BaseDetailAPIView):
    serializer_class = EmployeeDetailSerializer
    queryset = employee_queryset()

    def perform_destroy(self, instance):
        instance.delete(actor=self.request.user.get_username())


class EmployeeUpdateAPIView(EmployeeQuerysetMixin, BaseUpdateAPIView):
    serializer_class = EmployeeSerializer
    queryset = employee_queryset()


@method_decorator(never_cache, name='dispatch')
class EmployeeOptionsAPIView(BaseAPIMixin, APIView):
    """Minimal choices for employee forms, without lookup management permissions."""
    required_permissions = ('hrm.add_employee',)
    http_method_names = ['get', 'head', 'options']
    employee = None

    def get(self, request):
        def choices(model, field, value_field='pk'):
            attribute = 'effective_designation_id' if field == 'designation' else f'{field}_id'
            existing = getattr(self.employee, attribute, None)
            queryset = model.objects.filter(Q(is_active=True) | Q(**{value_field: existing}))
            return [{'value': row[value_field], 'label': row['name']}
                    for row in queryset.order_by('name', 'pk').values(value_field, 'name')]

        managers = Employee.objects.all()
        if self.employee:
            managers = managers.exclude(pk=self.employee.pk)
        manager_choices = [{'value': row['pk'], 'label': f"{row['full_name']} ({row['employee_code']})"}
                           for row in managers.order_by('full_name', 'pk').values('pk', 'full_name', 'employee_code')]
        if self.employee and self.employee.reports_to_id and not managers.filter(pk=self.employee.reports_to_id).exists():
            # Retain an existing relationship without disclosing an archived employee's identity.
            manager_choices.append({'value': self.employee.reports_to_id, 'label': 'Archived employee (existing)'})

        user_choices = []
        if request.user.has_perm('auth.change_user'):
            current_user = self.employee.user_id if self.employee else None
            users = get_user_model().objects.filter(Q(employee__isnull=True) | Q(pk=current_user))
            if not request.user.is_superuser:
                users = users.filter(is_superuser=False)
            user_choices = [{'value': user.pk, 'label': user.get_username()} for user in users.order_by('username', 'pk')]

        return Response({
            'department': choices(Department, 'department'),
            'designation': choices(Designation, 'designation'),
            'employment_type': choices(EmploymentType, 'employment_type', 'code'),
            'status': choices(EmployeeStatus, 'status', 'code'),
            'warehouse': choices(WareHouse, 'warehouse'),
            'reports_to': manager_choices, 'user': user_choices,
        })


class EmployeeEditOptionsAPIView(EmployeeOptionsAPIView):
    required_permissions = ('hrm.view_employee', 'hrm.change_employee')

    def get(self, request, pk):
        self.employee = get_object_or_404(with_effective_designation(employee_queryset()), pk=pk)
        return super().get(request)


# ==============================================================================
# Work Schedules, Attendance & Holidays
# ==============================================================================

class WorkScheduleResource:
    queryset = WorkSchedule.objects.all()
    serializer_class = WorkScheduleSerializer
    search_fields = ['code', 'name', 'description']


class WorkScheduleListCreateAPIView(WorkScheduleResource, BaseListCreateAPIView):
    response_key = 'work_schedule'


class WorkScheduleListAPIView(WorkScheduleResource, BaseListAPIView):
    pass


class WorkScheduleDetailAPIView(WorkScheduleResource, BaseDetailAPIView):
    pass


class WorkScheduleUpdateAPIView(WorkScheduleResource, BaseUpdateAPIView):
    pass


class AttendanceDateFilters(QueryParamFilterMixin):
    def apply_query_filters(self, queryset):
        fields = dict(self.parse_query_params())
        from_date = fields.pop('from_date', None)
        to_date = fields.pop('to_date', None)
        return self.filter_dates(queryset.filter(**fields), from_date, to_date)

    def filter_dates(self, queryset, from_date, to_date):
        if from_date:
            queryset = queryset.filter(**{f'{self.date_field}__gte': from_date})
        if to_date:
            queryset = queryset.filter(**{f'{self.date_field}__lte': to_date})
        return queryset


class EmployeeScheduleAssignmentResource:
    queryset = EmployeeScheduleAssignment.objects.select_related('employee', 'schedule')
    serializer_class = EmployeeScheduleAssignmentSerializer
    search_fields = ['schedule__code', 'schedule__name']
    ordering = ['employee_id', '-effective_from', '-pk']


class EffectiveDateFilters(AttendanceDateFilters):
    def filter_dates(self, queryset, from_date, to_date):
        if from_date:
            queryset = queryset.filter(Q(effective_to__isnull=True) | Q(effective_to__gte=from_date))
        if to_date:
            queryset = queryset.filter(effective_from__lte=to_date)
        return queryset


class EmployeeScheduleAssignmentListFilters(EffectiveDateFilters):
    filter_serializer_class = EmployeeScheduleAssignmentFilterSerializer


class EmployeeScheduleAssignmentListCreateAPIView(
        EmployeeScheduleAssignmentResource, EmployeeScheduleAssignmentListFilters, BaseListCreateAPIView):
    response_key = 'employee_schedule_assignment'


class EmployeeScheduleAssignmentListAPIView(
        EmployeeScheduleAssignmentResource, EmployeeScheduleAssignmentListFilters, BaseListAPIView):
    pass


class EmployeeScheduleAssignmentDetailAPIView(EmployeeScheduleAssignmentResource, BaseDetailAPIView):
    pass


class EmployeeScheduleAssignmentUpdateAPIView(EmployeeScheduleAssignmentResource, BaseUpdateAPIView):
    pass


class HolidayResource:
    queryset = Holiday.objects.select_related('warehouse')
    serializer_class = HolidaySerializer
    search_fields = ['name', 'warehouse__name', 'warehouse__code']
    ordering = ['date', 'name', 'pk']
    filter_serializer_class = HolidayFilterSerializer
    date_field = 'date'


class HolidayListCreateAPIView(HolidayResource, AttendanceDateFilters, BaseListCreateAPIView):
    response_key = 'holiday'


class HolidayListAPIView(HolidayResource, AttendanceDateFilters, BaseListAPIView):
    pass


class HolidayDetailAPIView(HolidayResource, BaseDetailAPIView):
    pass


class HolidayUpdateAPIView(HolidayResource, BaseUpdateAPIView):
    pass


class EmployeeAttendanceStatusResource:
    queryset = EmployeeAttendanceStatus.objects.all()
    serializer_class = EmployeeAttendanceStatusSerializer
    search_fields = ['code', 'name', 'description']


class EmployeeAttendanceStatusListCreateAPIView(EmployeeAttendanceStatusResource, BaseListCreateAPIView):
    response_key = 'employee_attendance_status'


class EmployeeAttendanceStatusListAPIView(EmployeeAttendanceStatusResource, BaseListAPIView):
    pass


class EmployeeAttendanceStatusDetailAPIView(EmployeeAttendanceStatusResource, BaseDetailAPIView):
    protected_codes = (EmployeeAttendanceStatus.Code.UNRECORDED,)


class EmployeeAttendanceStatusUpdateAPIView(EmployeeAttendanceStatusResource, BaseUpdateAPIView):
    pass


class AttendanceResource:
    queryset = Attendance.objects.select_related('employee', 'status')
    serializer_class = AttendanceSerializer
    search_fields = ['notes', 'status__code', 'status__name']
    ordering = ['-work_date', 'employee_id', '-pk']
    filter_serializer_class = AttendanceFilterSerializer
    date_field = 'work_date'


class AttendanceListCreateAPIView(AttendanceResource, AttendanceDateFilters, BaseListCreateAPIView):
    response_key = 'attendance'


@method_decorator(never_cache, name='dispatch')
class AttendanceImportAPIView(BaseAPIMixin, GenericAPIView):
    serializer_class = AttendanceCSVImportSerializer
    required_permissions = ('hrm.add_attendance',)
    parser_classes = [MultiPartParser]
    http_method_names = ['get', 'post', 'head', 'options']

    def get(self, request):
        return attendance_csv_template()

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.save_record(serializer, actor=request.user)
        return Response({'message': 'Attendance imported successfully.', **serializer.instance},
                        status=status.HTTP_201_CREATED)


class AttendanceListAPIView(AttendanceResource, AttendanceDateFilters, BaseListAPIView):
    pass


class AttendanceDetailAPIView(AttendanceResource, BaseDetailAPIView):
    pass


class AttendanceUpdateAPIView(AttendanceResource, BaseUpdateAPIView):
    pass


class AttendancePolicyResource:
    queryset = AttendancePolicy.objects.select_related('penalty_leave_type')
    serializer_class = AttendancePolicySerializer
    search_fields = ['penalty_leave_type__name']
    ordering = ['-effective_from', '-pk']


class AttendancePolicyListCreateAPIView(AttendancePolicyResource, BaseListCreateAPIView):
    response_key = 'attendance_policy'


class AttendancePolicyListAPIView(AttendancePolicyResource, BaseListAPIView):
    pass


@method_decorator(never_cache, name='dispatch')
class AttendancePolicyDetailAPIView(AttendancePolicyResource, BaseAPIMixin, RetrieveAPIView):
    http_method_names = ['get', 'head', 'options']


class AttendancePolicyUpdateAPIView(AttendancePolicyResource, BaseUpdateAPIView):
    pass


class AttendanceFormOptionsAPIView(HRMFormOptionsAPIView):
    def get_options(self, record):
        options = {}

        def lookup_choices(model, field, value_field='pk', include=()):
            existing = getattr(record, f'{field}_id', None)
            queryset = model.objects.filter(Q(is_active=True) | Q(**{f'{value_field}__in': (*include, existing)}))
            return [{'value': value, 'label': name} for value, name in
                    queryset.order_by('name', 'pk').values_list(value_field, 'name')]

        if self.model in (Attendance, EmployeeScheduleAssignment):
            options['employee'] = self.employee_choices(record)
        if self.model is Attendance:
            options['status'] = lookup_choices(EmployeeAttendanceStatus, 'status', 'code',
                                              include=(EmployeeAttendanceStatus.Code.UNRECORDED,))
        elif self.model is EmployeeScheduleAssignment:
            options['schedule'] = lookup_choices(WorkSchedule, 'schedule')
        elif self.model is Holiday:
            options['warehouse'] = lookup_choices(WareHouse, 'warehouse')
        return options


class AttendancePolicyOptionsAPIView(HRMFormOptionsAPIView):
    model = AttendancePolicy

    def get_options(self, record):
        existing = record.penalty_leave_type_id if record else None
        leave_types = LeaveType.objects.filter(Q(is_active=True, is_paid=True) | Q(pk=existing))
        return {
            'penalty_leave_type': [{'value': pk, 'label': name} for pk, name in leave_types.values_list('pk', 'name')],
            'deduction_basis': [{'value': value, 'label': label} for value, label in AttendancePolicy.DeductionBasis.choices],
            'deduction_divisor': [{'value': value, 'label': label} for value, label in AttendancePolicy.DeductionDivisor.choices],
        }


# ==============================================================================
# Leave Types & Leave Requests
# ==============================================================================

class LeaveTypeResource(HRMLookupQuerysetMixin):
    queryset = LeaveType.objects.all()
    serializer_class = LeaveTypeSerializer


class LeaveTypeListCreateAPIView(LeaveTypeResource, BaseListCreateAPIView):
    response_key = 'leave_type'


class LeaveTypeListAPIView(LeaveTypeResource, BaseListAPIView):
    pass


class LeaveTypeDetailAPIView(LeaveTypeResource, BaseDetailAPIView):
    pass


class LeaveTypeUpdateAPIView(LeaveTypeResource, BaseUpdateAPIView):
    pass


class LeaveRequestResource:
    queryset = LeaveRequest.objects.select_related('employee', 'leave_type')
    serializer_class = LeaveRequestSerializer
    search_fields = ['leave_type__name', 'status']
    ordering = ['-start_date', '-pk']

    def get_queryset(self):
        return leave_requests_for_user(super().get_queryset(), self.request.user)


class LeaveRequestListFilters(QueryParamFilterMixin):
    filter_serializer_class = LeaveRequestFilterSerializer


class LeaveRequestListCreateAPIView(LeaveRequestListFilters, LeaveRequestResource, BaseListCreateAPIView):
    response_key = 'leave_request'


class LeaveRequestListAPIView(LeaveRequestListFilters, LeaveRequestResource, BaseListAPIView):
    pass


@method_decorator(never_cache, name='dispatch')
class LeaveRequestDetailAPIView(LeaveRequestResource, BaseAPIMixin, RetrieveAPIView):
    http_method_names = ['get', 'head', 'options']


@method_decorator(never_cache, name='dispatch')
class LeaveRequestOptionsAPIView(BaseAPIMixin, APIView):
    required_permissions = (ADD_LEAVE_PERMISSION,)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        options = {}
        employees = Employee.objects.order_by('full_name', 'pk')
        if request.user.has_perm(REVIEW_LEAVE_PERMISSION):
            options['employee'] = [
                {'value': pk, 'label': f'{name} ({code})'}
                for pk, name, code in employees.values_list('pk', 'full_name', 'employee_code')
            ]
        elif not employees.filter(user_id=request.user.pk).exists():
            raise PermissionDenied('Your login must be linked to an employee to apply for leave.')
        options['leave_type'] = [
            {'value': pk, 'label': f"{name} ({'Paid' if paid else 'Unpaid'})"}
            for pk, name, paid in LeaveType.objects.filter(is_active=True).values_list('pk', 'name', 'is_paid')
        ]
        return Response(options)


class LeaveReviewConflict(APIException):
    status_code = 409
    default_detail = 'Only a pending leave request can be reviewed.'
    default_code = 'leave_review_conflict'


@method_decorator(never_cache, name='dispatch')
class LeaveRequestReviewAPIView(BaseAPIMixin, APIView):
    required_permissions = (VIEW_LEAVE_PERMISSION, REVIEW_LEAVE_PERMISSION)
    http_method_names = ['post', 'options']

    def post(self, request, pk):
        serializer = LeaveReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            leave = review_leave_request(pk, request.user, serializer.validated_data['status'])
        except LeaveRequest.DoesNotExist as exc:
            raise NotFound('Leave request not found.') from exc
        except LeaveAlreadyReviewed as exc:
            raise LeaveReviewConflict() from exc
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict) from exc
        return Response(LeaveRequestSerializer(leave).data)


# ==============================================================================
# Leave Balances (merged from leave_balance_api.py)
# ==============================================================================

class LeaveBalanceFilter(serializers.Serializer):
    as_of = serializers.DateField(default=timezone.localdate)


class LeaveBalanceAllocationSerializer(serializers.Serializer):
    year = serializers.IntegerField(min_value=1, max_value=9999)
    finalize_carry = serializers.BooleanField(default=False)
    reconcile_approved = serializers.BooleanField(default=False)


class LeaveBalanceSerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    leave_type_name = serializers.CharField(source='leave_type.name', read_only=True)
    carry_expires_on = serializers.DateField(read_only=True)
    available_days = serializers.SerializerMethodField()
    reserved_days = serializers.SerializerMethodField()
    carry_status = serializers.SerializerMethodField()

    def get_available_days(self, balance):
        buckets = self.context['plan'].available_buckets(balance, self.context['as_of'])
        if not balance.carry_finalized and self.context['as_of'] <= balance.carry_expires_on:
            return None
        return f'{sum(buckets):.2f}'

    def get_reserved_days(self, balance):
        used = self.context['plan'].used
        return f'{used[balance.pk, ANNUAL] + used[balance.pk, CARRY]:.2f}'

    def get_carry_status(self, balance):
        if not balance.carry_finalized:
            return 'Pending'
        return 'Expired' if self.context['as_of'] > balance.carry_expires_on else 'Available'

    class Meta:
        model = LeaveBalance
        fields = ['id', 'employee_name', 'employee_code', 'leave_type_name', 'year', 'annual_quota_days',
                  'annual_used_days', 'carried_days', 'carry_used_days', 'carry_expires_on', 'carry_status',
                  'reserved_days', 'available_days']


class LeaveBalanceListAPIView(BaseListAPIView):
    queryset = LeaveBalance.objects.select_related('employee', 'leave_type')
    serializer_class = LeaveBalanceSerializer
    required_permissions = (VIEW_LEAVE_BALANCE,)
    ordering = ['employee__full_name', 'employee_id', 'leave_type__name', 'pk']
    search_fields = ['employee__employee_code', 'employee__full_name', 'leave_type__name']

    def list(self, request, *args, **kwargs):
        if not can_view_leave_balances(request.user):
            raise PermissionDenied('Your login must be linked to a current employee to view leave balances.')
        params = LeaveBalanceFilter(data=request.query_params.dict())
        params.is_valid(raise_exception=True)
        day = params.validated_data['as_of']
        queryset = self.filter_queryset(self.get_queryset()).filter(year=day.year)
        if not request.user.has_perms(VIEW_ALL_LEAVE_BALANCES):
            queryset = queryset.filter(employee__user_id=request.user.pk, employee__is_archived=False)
        page = self.paginate_queryset(queryset)
        plan = BalancePlan({row.employee_id for row in page}, {day.year})
        serializer = self.get_serializer(page, many=True, context={'as_of': day, 'plan': plan})
        return self.get_paginated_response(serializer.data)


@method_decorator(never_cache, name='dispatch')
class LeaveBalanceAllocationAPIView(BaseAPIMixin, APIView):
    required_permissions = ALLOCATE_LEAVE_BALANCES
    http_method_names = ['post', 'options']

    def post(self, request):
        serializer = LeaveBalanceAllocationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        actor = request.user.get_username()
        try:
            counts = prepare_leave_balances(values['year'], actor, finalize_carry=values['finalize_carry'],
                                            reconcile=values['reconcile_approved'])
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc
        return Response({'message': 'Leave balance allocation complete.', **counts})


# ==============================================================================
# Notices (merged from notice_api.py)
# ==============================================================================

class NoticeTextField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail('invalid')
        return super().to_internal_value(data)


class NoticeSerializer(serializers.ModelSerializer):
    title = NoticeTextField(max_length=255)
    message = NoticeTextField()
    department_id = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    audience = serializers.SerializerMethodField()
    created_at_display = serializers.DateTimeField(source='created_at', format='%Y-%m-%d %H:%M:%S', read_only=True)

    class Meta:
        model = Notice
        fields = ['id', 'title', 'message', 'department_id', 'audience', 'created_at', 'created_at_display']

    def get_audience(self, notice):
        return notice.department.name if notice.department_id is not None else 'All employees'

    def create(self, validated_data):
        department_id = validated_data['department_id']
        if department_id is not None:
            departments = Department.objects.filter(pk=department_id, is_active=True)
            # The shared create transaction holds this lock on SQLite and other databases.
            if not departments.update(updated_at=F('updated_at')):
                raise serializers.ValidationError({'department_id': 'Select an active department.'})
        return super().create(validated_data)


class NoticeFeedPermission(BasePermission):
    message = 'Your login must be linked to a current employee to view notices.'

    def has_permission(self, request, view):
        return request.method not in ('GET', 'HEAD', 'OPTIONS') or can_view_notices(request.user)


class NoticeListCreateAPIView(BaseListCreateAPIView):
    queryset = Notice.objects.filter(deleted_at__isnull=True).select_related('department')
    serializer_class = NoticeSerializer
    permission_classes = [*BaseListCreateAPIView.permission_classes, NoticeFeedPermission]
    required_permissions = {'GET': (VIEW_NOTICE_PERMISSION,), 'POST': NOTICE_PUBLISH_PERMISSIONS}
    ordering = Notice._meta.ordering
    search_fields = ['title']
    response_key = 'notice'

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if user.has_perms(NOTICE_BOARD_PERMISSIONS):
            return queryset
        employees = Employee.objects.filter(user_id=user.pk).order_by()
        return queryset.filter(Exists(employees)).filter(
            Q(department_id__isnull=True) | Q(department_id__in=employees.values('department_id'))
        )

    def perform_create(self, serializer):
        user = self.request.user
        actor = user.get_username()
        self.save_record(serializer, created_by=user, create_by=actor, modified_by=actor)


@method_decorator(never_cache, name='dispatch')
class NoticeOptionsAPIView(BaseAPIMixin, APIView):
    required_permissions = NOTICE_PUBLISH_PERMISSIONS
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        departments = Department.objects.filter(is_active=True).values_list('pk', 'name')
        return Response({'departments': [{'value': pk, 'label': name} for pk, name in departments]})


@method_decorator(never_cache, name='dispatch')
class NoticeRemoveAPIView(BaseAPIMixin, APIView):
    required_permissions = NOTICE_REMOVE_PERMISSIONS
    http_method_names = ['delete', 'options']

    @transaction.atomic
    def delete(self, request, pk):
        notices = Notice.objects.filter(pk=pk)
        now = timezone.now()
        if not notices.filter(deleted_at__isnull=True).update(
            deleted_at=now, deleted_by=request.user, updated_at=now, modified_by=request.user.get_username()
        ):
            raise NotFound('Notice not found.')
        record_activity(notices.get(), 'deleted', actor=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ==============================================================================
# Promotions & Designation History (merged from promotion_api.py)
# ==============================================================================

def history_queryset():
    queryset = EmployeeDesignationChange.objects.select_related('recorded_by')
    return with_previous_designation(queryset).annotate(
        is_superseded=Exists(EmployeeDesignationChange.objects.filter(supersedes_id=OuterRef('pk'))),
        date_eligible=Case(When(valid_history_dates(), then=Value(True)), default=Value(False)),
    )


def change_status(entry):
    if entry.kind == HISTORY.OPENING:
        return 'Opening assignment'
    if entry.is_superseded:
        return 'Superseded'
    if entry.kind == HISTORY.CANCEL:
        return 'Cancelled'
    if not entry.date_eligible:
        return 'Skipped outside employment'
    return 'Scheduled' if entry.effective_date > business_date() else 'Effective'


class DesignationHistorySerializer(serializers.ModelSerializer):
    previous_designation_name = serializers.SerializerMethodField()
    recorded_by_name = serializers.CharField(source='recorded_by.get_username', default=None, read_only=True)
    status = serializers.SerializerMethodField()

    def get_previous_designation_name(self, entry):
        if entry.kind == HISTORY.OPENING:
            return ''
        if entry.is_superseded or entry.kind == HISTORY.CANCEL:
            return entry.recorded_previous_designation_name
        return entry.effective_previous_name or ''

    def get_status(self, entry):
        return change_status(entry)

    class Meta:
        model = EmployeeDesignationChange
        fields = ['id', 'employee_id', 'employee_code', 'employee_name', 'designation_id', 'designation_name',
                  'previous_designation_name', 'recorded_previous_designation_name', 'effective_date', 'kind', 'status',
                  'supersedes_id', 'remarks', 'recorded_by_id', 'recorded_by_name', 'created_at']
        read_only_fields = fields


class PromotionInputSerializer(serializers.Serializer):
    employee_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    designation_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    effective_date = serializers.DateField()
    remarks = serializers.CharField(max_length=255, allow_blank=True, default='')


class PromotionCorrectionSerializer(serializers.Serializer):
    designation_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, allow_null=True)
    remarks = serializers.CharField(max_length=255)


class PromotionFilters(serializers.Serializer):
    employee_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)


def save_history(operation, actor, **data):
    try:
        entry = operation(actor=actor, **data)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.message_dict) from exc
    except DesignationConflict as exc:
        return error_response(409, code='designation_conflict', message=str(exc))
    except IntegrityError:
        return error_response(409, code='designation_conflict',
                              message='Designation history changed. Refresh the page and try again.')
    except OperationalError as exc:
        if not _is_lock_error(exc):
            raise
        return error_response(409, code='designation_busy', message='Designation history is busy. Try again shortly.')
    return Response({'message': 'Designation history recorded.',
                     'designation_change': DesignationHistorySerializer(history_queryset().get(pk=entry.pk)).data},
                    status=status.HTTP_201_CREATED)


class PromotionListCreateAPIView(QueryParamFilterMixin, BaseListCreateAPIView):
    queryset = history_queryset()
    serializer_class = DesignationHistorySerializer
    filter_serializer_class = PromotionFilters
    required_permissions = {'GET': (VIEW_PROMOTIONS,), 'POST': RECORD_PROMOTIONS}
    ordering = ['-effective_date', '-pk']
    search_fields = ['employee_name', 'employee_code', 'designation_name', 'recorded_previous_designation_name']

    def create(self, request, *args, **kwargs):
        serializer = PromotionInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return save_history(record_designation_change, request.user, **serializer.validated_data)


@method_decorator(never_cache, name='dispatch')
class PromotionDetailAPIView(BaseAPIMixin, RetrieveAPIView):
    queryset = history_queryset()
    serializer_class = DesignationHistorySerializer
    required_permissions = (VIEW_PROMOTIONS,)
    http_method_names = ['get', 'head', 'options']


@method_decorator(never_cache, name='dispatch')
class PromotionCorrectionAPIView(BaseAPIMixin, APIView):
    required_permissions = CORRECT_PROMOTIONS
    http_method_names = ['post', 'options']

    def post(self, request, pk):
        target = get_object_or_404(EmployeeDesignationChange, pk=pk)
        serializer = PromotionCorrectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return save_history(correct_designation_change, request.user, target=target, **serializer.validated_data)


@method_decorator(never_cache, name='dispatch')
class CorrectionOptionsAPIView(BaseAPIMixin, APIView):
    required_permissions = CORRECT_PROMOTIONS
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        titles = Designation.objects.filter(is_active=True).values_list('pk', 'name')
        return Response({'designation_id': [{'value': pk, 'label': name} for pk, name in titles]})


class PromotionOptionsAPIView(CorrectionOptionsAPIView):
    required_permissions = RECORD_PROMOTIONS

    def get(self, request):
        response = super().get(request)
        employees = eligible_employees().values_list('pk', 'full_name', 'employee_code')
        response.data['employee_id'] = [{'value': pk, 'label': f'{name} ({code})'} for pk, name, code in employees]
        return response


# ==============================================================================
# Salary Configuration
# ==============================================================================

class SalaryConfigurationBusy(APIException):
    status_code = 409
    default_detail = 'This salary configuration is being updated. Please retry.'
    default_code = 'salary_configuration_busy'


class SalaryConfigurationResource:
    def handle_exception(self, exc):
        if _is_lock_error(exc):
            exc = SalaryConfigurationBusy()
        return super().handle_exception(exc)


class SalaryComponentResource(SalaryConfigurationResource, HRMLookupQuerysetMixin):
    queryset = SalaryComponent.objects.all()
    serializer_class = SalaryComponentSerializer
    search_fields = [*HRMLookupQuerysetMixin.search_fields, 'type', 'category']


class SalaryComponentListCreateAPIView(SalaryComponentResource, BaseListCreateAPIView):
    response_key = 'salary_component'


class SalaryComponentListAPIView(SalaryComponentResource, BaseListAPIView):
    pass


class SalaryComponentDetailAPIView(SalaryComponentResource, BaseDetailAPIView):
    pass


class SalaryComponentUpdateAPIView(SalaryComponentResource, BaseUpdateAPIView):
    pass


class SalaryStructureResource(SalaryConfigurationResource, HRMLookupQuerysetMixin):
    queryset = SalaryStructure.objects.all()
    serializer_class = SalaryStructureSerializer


class SalaryStructureListCreateAPIView(SalaryStructureResource, BaseListCreateAPIView):
    response_key = 'salary_structure'


class SalaryStructureListAPIView(SalaryStructureResource, BaseListAPIView):
    pass


class SalaryStructureDetailAPIView(SalaryStructureResource, BaseDetailAPIView):
    pass


class SalaryStructureUpdateAPIView(SalaryStructureResource, BaseUpdateAPIView):
    pass


class SalaryStructureLineResource(SalaryConfigurationResource):
    queryset = SalaryStructureLine.objects.select_related('salary_structure', 'component')
    serializer_class = SalaryStructureLineSerializer
    search_fields = ['salary_structure__code', 'salary_structure__name', 'component__code', 'component__name']
    ordering = ['salary_structure_id', 'pk']


class SalaryStructureLineListFilters(QueryParamFilterMixin):
    filter_serializer_class = SalaryStructureLineFilterSerializer


class SalaryStructureLineListCreateAPIView(SalaryStructureLineResource, SalaryStructureLineListFilters, BaseListCreateAPIView):
    response_key = 'salary_structure_line'


class SalaryStructureLineListAPIView(SalaryStructureLineResource, SalaryStructureLineListFilters, BaseListAPIView):
    pass


class SalaryStructureLineDetailAPIView(SalaryStructureLineResource, BaseDetailAPIView):
    @transaction.atomic
    def perform_destroy(self, instance):
        line = lock_salary_record(SalaryStructureLine, instance.pk)
        lock_salary_record(SalaryStructure, line.salary_structure_id)
        check_basic_salary_line_removal(line)
        return super().perform_destroy(line)


class SalaryStructureLineUpdateAPIView(SalaryStructureLineResource, BaseUpdateAPIView):
    pass


class EmployeeCompensationResource(SalaryConfigurationResource):
    queryset = EmployeeCompensation.objects.select_related('employee', 'salary_structure')
    serializer_class = EmployeeCompensationSerializer
    search_fields = ['salary_structure__code', 'salary_structure__name']
    ordering = ['employee_id', '-effective_from', '-pk']


class EmployeeCompensationListFilters(EffectiveDateFilters):
    filter_serializer_class = EmployeeCompensationFilterSerializer


class EmployeeCompensationListCreateAPIView(EmployeeCompensationResource, EmployeeCompensationListFilters, BaseListCreateAPIView):
    response_key = 'employee_compensation'


class EmployeeCompensationListAPIView(EmployeeCompensationResource, EmployeeCompensationListFilters, BaseListAPIView):
    pass


class EmployeeCompensationDetailAPIView(EmployeeCompensationResource, BaseDetailAPIView):
    pass


class EmployeeCompensationUpdateAPIView(EmployeeCompensationResource, BaseUpdateAPIView):
    pass


class SalaryFormOptionsAPIView(HRMFormOptionsAPIView):
    def get_options(self, record):
        def lookup_choices(model, field, value_field='pk', eligibility=None):
            existing = getattr(record, f'{field}_id', None)
            available = Q(is_active=True) if eligibility is None else Q(is_active=True) & eligibility
            rows = model.objects.filter(available | Q(**{value_field: existing})).order_by('name', 'pk')
            return [{'value': value, 'label': f'{name} ({code})'}
                    for value, name, code in rows.values_list(value_field, 'name', 'code')]

        if self.model is SalaryComponent:
            return {'type': [{'value': value, 'label': label} for value, label in SalaryComponent.Kind.choices]}
        if self.model is SalaryStructure:
            return {'currency': lookup_choices(Currency, 'currency', 'code')}
        if self.model is SalaryStructureLine:
            return {
                'salary_structure': lookup_choices(SalaryStructure, 'salary_structure'),
                'component': lookup_choices(SalaryComponent, 'component'),
                'calculation_method': [{'value': value, 'label': label}
                                       for value, label in SalaryStructureLine.CalculationMethod.choices],
            }

        basic_lines = SalaryStructureLine.objects.filter(calculation_method=SalaryStructureLine.CalculationMethod.BASIC_SALARY)
        return {
            'employee': self.employee_choices(record),
            'salary_structure': lookup_choices(SalaryStructure, 'salary_structure',
                                               eligibility=Q(pk__in=basic_lines.values('salary_structure_id'))),
        }


# ==============================================================================
# Payroll Runs & Salary Payments (merged from payroll_api.py)
# ==============================================================================

class PayrollInputSerializer(serializers.Serializer):
    month = serializers.DateField()
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.filter(is_active=True))

    def validate_month(self, value):
        if value.day != 1:
            raise serializers.ValidationError('Use the first calendar day of the payroll month.')
        return value


class PayrollSaveSerializer(PayrollInputSerializer):
    preview_token = serializers.RegexField(r'\A[0-9a-f]{64}\Z')


class PayslipLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = PayslipLine
        fields = ['code', 'name', 'type', 'amount', 'calculation_inputs']


class PayslipSerializer(serializers.ModelSerializer):
    lines = PayslipLineSerializer(many=True, read_only=True)

    class Meta:
        model = Payslip
        fields = ['id', 'employee', 'employee_code', 'employee_name', 'department_name', 'designation_name', 'gross_pay', 'total_deductions', 'net_pay',
                  'calculation_inputs', 'warnings', 'lines']


class PayrollRunSerializer(serializers.ModelSerializer):
    month = serializers.DateField(source='period.month', format='%Y-%m', read_only=True)
    currency = serializers.CharField(source='currency_id', read_only=True)
    status_name = serializers.CharField(source='get_status_display', read_only=True)
    calculated_by = serializers.SerializerMethodField()

    def get_calculated_by(self, obj):
        return obj.calculated_by.get_username()

    class Meta:
        model = PayrollRun
        fields = ['id', 'month', 'currency', 'status', 'status_name', 'calculated_at', 'calculated_by']


class PayrollEventSerializer(serializers.ModelSerializer):
    actor = serializers.SlugRelatedField(slug_field='username', read_only=True)

    class Meta:
        model = PayrollEvent
        fields = ['action', 'actor', 'note', 'data', 'created_at']


class SalaryPaymentSerializer(serializers.ModelSerializer):
    resolved_by = serializers.SlugRelatedField(slug_field='username', read_only=True)
    status_name = serializers.CharField(source='get_status_display', read_only=True)
    method_name = serializers.CharField(source='get_method_display', read_only=True)

    class Meta:
        model = SalaryPayment
        fields = ['id', 'payslip', 'amount', 'method', 'method_name', 'status', 'status_name', 'reference', 'paid_on',
                  'failure_reason', 'created_at', 'create_by', 'resolved_at', 'resolved_by']


class PayrollRunDetailSerializer(PayrollRunSerializer):
    payslips = PayslipSerializer(many=True, read_only=True)

    class Meta(PayrollRunSerializer.Meta):
        fields = [*PayrollRunSerializer.Meta.fields, 'payslips', 'reviewed_at', 'approved_at']

    def to_representation(self, run):
        data = super().to_representation(run)
        user = self.context['request'].user
        can_view_payment = user.has_perms(PAYROLL_PAYMENT_VIEW)
        events = run.events.all()
        if not can_view_payment:
            events = events.exclude(action__startswith='payment_')
        data['events'] = PayrollEventSerializer(events.select_related('actor'), many=True).data
        data['available_actions'] = [action for action, (allowed, _, _) in RUN_ACTIONS.items() if run.status in allowed
                                     and user.has_perms(PAYROLL_APPROVE if action == 'approve' else PAYROLL_REVIEW)]
        data['published'] = run.status in FINALIZED
        data['can_pay'] = run.status in ('approved', 'payment_processing') and user.has_perms(PAYROLL_PAYMENT_WRITE)
        if can_view_payment:
            paid, pending = payments_by_slip(run)
            for slip_data in data['payslips']:
                pk = slip_data['id']
                total = Decimal(slip_data['net_pay'])
                slip_data.update(paid_amount=money(paid.get(pk, 0)), pending_amount=money(pending.get(pk, 0)),
                                 available_amount=money(total - paid.get(pk, 0) - pending.get(pk, 0)))
            attempts = SalaryPayment.objects.filter(payslip__payroll_run=run).select_related('resolved_by')
            data['payments'] = SalaryPaymentSerializer(attempts, many=True).data
        return data


class PayrollRunListAPIView(BaseListAPIView):
    queryset = PayrollRun.objects.select_related('period', 'calculated_by')
    serializer_class = PayrollRunSerializer
    search_fields = ['period__month', 'currency__code', 'status']
    ordering = ['-period__month', 'currency_id', 'pk']


@method_decorator(never_cache, name='dispatch')
class PayrollRunDetailAPIView(BaseAPIMixin, RetrieveAPIView):
    queryset = PayrollRun.objects.select_related('period', 'calculated_by').prefetch_related('payslips__lines')
    serializer_class = PayrollRunDetailSerializer
    required_permissions = PAYROLL_DETAIL
    http_method_names = ['get', 'head', 'options']

    @transaction.atomic
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


@method_decorator(never_cache, name='dispatch')
class PayrollOptionsAPIView(BaseAPIMixin, APIView):
    required_permissions = PAYROLL_CALCULATE
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        currencies = Currency.objects.filter(is_active=True).order_by('name', 'pk').values_list('code', 'name')
        return Response({'currency': [{'value': code, 'label': f'{name} ({code})'} for code, name in currencies]})


@method_decorator(never_cache, name='dispatch')
class PayrollPreviewAPIView(BaseAPIMixin, APIView):
    required_permissions = PAYROLL_CALCULATE
    http_method_names = ['post', 'options']

    @transaction.atomic
    def post(self, request):
        serializer = PayrollInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        month = serializer.validated_data['month']
        currency = serializer.validated_data['currency'].code
        preview = preview_payroll(month, currency)
        if PayrollRun.objects.filter(period__month=month, currency_id=currency).exclude(
            status__in=RECALCULABLE,
        ).exists():
            preview['blockers'].append('This payroll run is locked.')
            preview.update(can_calculate=False, preview_token=None)
        return Response(preview)


@method_decorator(never_cache, name='dispatch')
class PayrollCalculateAPIView(BaseAPIMixin, APIView):
    required_permissions = PAYROLL_CALCULATE
    http_method_names = ['post', 'options']

    def post(self, request):
        try:
            serializer = PayrollSaveSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            run, created = save_payroll(data['month'], data['currency'].code, data['preview_token'], request.user)
        except PayrollBlocked as exc:
            return error_response(409, code='payroll_blocked', message=str(exc), data={'preview': exc.preview})
        except PayrollConflict as exc:
            return error_response(409, code='payroll_conflict', message=str(exc))
        except OperationalError as exc:
            if not _is_lock_error(exc):
                raise
            return error_response(409, code='payroll_busy',
                                  message='Payroll data is busy. Preview the period and try again.')
        except IntegrityError:
            return error_response(409, code='payroll_conflict',
                                  message='Payroll data changed while saving. Preview the period and try again.')
        return Response(PayrollRunSerializer(run).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@method_decorator(never_cache, name='dispatch')
class PayrollActionAPIView(BaseAPIMixin, APIView):
    http_method_names = ['post', 'options']

    def handle_exception(self, exc):
        if isinstance(exc, PayrollConflict):
            return error_response(409, code='payroll_conflict', message=str(exc))
        if isinstance(exc, IntegrityError) or _is_lock_error(exc):
            return error_response(409, code='payroll_conflict',
                                  message='Payroll data changed during this operation. Refresh and try again.')
        return super().handle_exception(exc)


class PayrollRunTransitionAPIView(PayrollActionAPIView):
    action = ''

    @property
    def required_permissions(self):
        return PAYROLL_APPROVE if self.action == 'approve' else PAYROLL_REVIEW

    def post(self, request, pk):
        note = serializers.CharField(max_length=1000, allow_blank=self.action not in ('reject', 'cancel')).run_validation(
            request.data.get('note', ''),
        )
        return Response(PayrollRunSerializer(transition_run(pk, self.action, request.user, note)).data)


class SalaryPaymentInputSerializer(serializers.Serializer):
    payslip = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    amount = serializers.DecimalField(min_value=Decimal('0.0001'), max_digits=18, decimal_places=4)
    method = serializers.ChoiceField(choices=SalaryPayment.Method.choices)
    request_key = serializers.UUIDField()


class SalaryPaymentOutcomeSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=['succeeded', 'failed'])
    reference = serializers.CharField(max_length=120, allow_blank=True, default='')
    paid_on = serializers.DateField(allow_null=True, default=None)
    failure_reason = serializers.CharField(max_length=255, allow_blank=True, default='')

    def validate(self, attrs):
        if attrs['status'] == 'succeeded':
            if not attrs['reference'] or attrs['paid_on'] is None:
                raise serializers.ValidationError('A successful payment requires a reference and payment date.')
            if attrs['paid_on'] > timezone.localdate():
                raise serializers.ValidationError({'paid_on': 'Use the date of the actual payment.'})
            if attrs['failure_reason']:
                raise serializers.ValidationError({'failure_reason': 'Clear the failure reason for a successful payment.'})
        elif not attrs['failure_reason'] or attrs['paid_on'] is not None:
            raise serializers.ValidationError('A failed attempt requires a failure reason and an empty payment date.')
        return attrs


class SalaryPaymentCreateAPIView(PayrollActionAPIView):
    required_permissions = PAYROLL_PAYMENT_WRITE

    def post(self, request, pk):
        serializer = SalaryPaymentInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment, created = create_payment(pk, request.user, **serializer.validated_data)
        return Response(SalaryPaymentSerializer(payment).data, status=201 if created else 200)


class SalaryPaymentResolveAPIView(PayrollActionAPIView):
    required_permissions = PAYROLL_PAYMENT_WRITE

    def post(self, request, pk, payment_id):
        serializer = SalaryPaymentOutcomeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment = resolve_payment(pk, payment_id, request.user, **serializer.validated_data)
        return Response(SalaryPaymentSerializer(payment).data)


# ==============================================================================
# Payroll Inputs (merged from payroll_inputs.py)
# ==============================================================================

def _guard_open_period(month, currency):
    month = month.replace(day=1)
    PayrollPeriod.objects.filter(month=month).update(month=F('month'))
    if PayrollRun.objects.filter(period__month=month, currency_id=currency, status__in=FINALIZED).exists():
        raise RecordInUse('This payroll period and currency have already been approved.')


def _check_input_write(model, instance, changes):
    if model is PayrollAdjustment:
        if instance:
            if instance.status != PayrollAdjustment.Status.DRAFT:
                raise RecordInUse('Only draft payroll adjustments can be edited or deleted.')
            _guard_open_period(instance.effective_on, instance.currency_id)
        if changes:
            currency = changes.get('currency')
            _guard_open_period(changes.get('effective_on', getattr(instance, 'effective_on', None)),
                               currency.code if currency else instance.currency_id)
    elif model is PayrollDeductionRule:
        structures = {instance.salary_structure_id} if instance else set()
        if 'salary_structure' in changes:
            structures.add(changes['salary_structure'].pk)
        for pk in sorted(structures):
            lock_salary_record(SalaryStructure, pk)
        if changes:
            component = changes.get('component')
            lock_salary_record(SalaryComponent, component.pk if component else instance.component_id)
    elif model is EmployeeLoan and instance and instance.installments.exists():
        fields = ('employee', 'currency', 'reference', 'principal', 'disbursed_on')
        if any(key in changes and changes[key] != getattr(instance, key) for key in fields):
            raise RecordInUse('Loan terms are locked once installments are scheduled.')
    elif model is LoanInstallment:
        loan = changes.get('loan', getattr(instance, 'loan', None))
        loan_ids = {item for item in (getattr(instance, 'loan_id', None), loan.pk if loan else None) if item}
        for pk in sorted(loan_ids):
            lock_salary_record(EmployeeLoan, pk)
        if instance:
            if instance.recovered_line_id:
                raise RecordInUse('This installment has been recovered through payroll.')
            _guard_open_period(instance.month, instance.loan.currency_id)
        if changes:
            _guard_open_period(changes.get('month', getattr(instance, 'month', None)), loan.currency_id)


class PayrollInputWriteMixin:
    def handle_exception(self, exc):
        if _is_lock_error(exc):
            exc = RecordInUse('Payroll data is being updated. Please retry.')
        return super().handle_exception(exc)

    @transaction.atomic
    def save_record(self, serializer, **audit):
        model = self.queryset.model
        if serializer.instance:
            serializer.instance = lock_salary_record(model, serializer.instance.pk)
        _check_input_write(model, serializer.instance, serializer.validated_data)
        serializer.validated_data.update(serializer.validate(dict(serializer.validated_data)))
        numeric_fields = {key: value for key, value in serializer.validated_data.items() if isinstance(value, Decimal)}
        super().save_record(serializer, **audit)
        if numeric_fields:
            serializer.instance.refresh_from_db(fields=list(numeric_fields))
            if any(getattr(serializer.instance, key) != value for key, value in numeric_fields.items()):
                raise ValidationError('The database could not store the entered amounts exactly.')

    @transaction.atomic
    def perform_destroy(self, instance):
        current = lock_salary_record(self.queryset.model, instance.pk)
        _check_input_write(self.queryset.model, current, {})
        return super().perform_destroy(current)


class InputListCreateAPIView(PayrollInputWriteMixin, BaseListCreateAPIView):
    response_key = ''


class InputDetailAPIView(PayrollInputWriteMixin, BaseDetailAPIView):
    pass


class InputUpdateAPIView(PayrollInputWriteMixin, BaseUpdateAPIView):
    pass


def _input_choices(queryset, field='pk', label_field='name'):
    return [{'value': key, 'label': label} for key, label in queryset.order_by(label_field, 'pk').values_list(field, label_field)]


def _enum_choices(field):
    return [{'value': key, 'label': label} for key, label in field.choices]


class PayrollInputOptionsAPIView(HRMFormOptionsAPIView):
    def get_options(self, current):
        data = {}
        if self.model in (PayrollAdjustment, EmployeeLoan):
            data['employee'] = [{'value': employee.pk, 'label': f'{employee.full_name} ({employee.employee_code})'}
                                for employee in Employee.objects.order_by('full_name', 'pk')]
            if current and current.employee.is_archived:
                data['employee'].append({'value': current.employee_id, 'label': 'Archived employee (existing)'})
            data['currency'] = _input_choices(
                Currency.objects.filter(Q(is_active=True) | Q(code=getattr(current, 'currency_id', None))),
                'code', 'code',
            )
        if self.model is PayrollAdjustment:
            data['component'] = _input_choices(
                SalaryComponent.objects.filter(Q(is_active=True) | Q(pk=getattr(current, 'component_id', None))),
            )
            data['source'] = _enum_choices(PayrollAdjustment.Source)
            slips = Payslip.objects.filter(payroll_run__status__in=FINALIZED).select_related('payroll_run__period')
            data['correction_of'] = [
                {'value': slip.pk, 'label': f'{slip.employee_name} - {slip.payroll_run.period} ({slip.payroll_run.currency_id})'}
                for slip in slips
            ] if self.request.user.has_perms(PAYROLL_DETAIL) else []
        elif self.model is PayrollDeductionRule:
            data['salary_structure'] = _input_choices(
                SalaryStructure.objects.filter(Q(is_active=True) | Q(pk=getattr(current, 'salary_structure_id', None))),
            )
            data['component'] = _input_choices(
                SalaryComponent.objects.filter(Q(is_active=True, type=SalaryComponent.Kind.DEDUCTION)
                                               | Q(pk=getattr(current, 'component_id', None))),
            )
            data['method'] = _enum_choices(PayrollDeductionRule.Method)
        elif self.model is LoanInstallment:
            data['loan'] = [{'value': item.pk, 'label': f'{item.reference} - {item.employee.full_name} ({item.currency_id})'}
                            for item in EmployeeLoan.objects.select_related('employee').order_by('reference')]
        return data


@method_decorator(never_cache, name='dispatch')
class PayrollAdjustmentReviewAPIView(BaseAPIMixin, APIView):
    required_permissions = PAYROLL_REVIEW_ADJUSTMENT
    http_method_names = ['post', 'options']

    @transaction.atomic
    def post(self, request, pk):
        decision = serializers.ChoiceField(choices=['approved', 'cancelled']).run_validation(request.data.get('status'))
        record = lock_salary_record(PayrollAdjustment, pk)
        _guard_open_period(record.effective_on, record.currency_id)
        if record.status == decision:
            return Response(PayrollAdjustmentSerializer(record).data)
        if record.status == PayrollAdjustment.Status.CANCELLED or (
            decision == PayrollAdjustment.Status.APPROVED and record.status != PayrollAdjustment.Status.DRAFT
        ):
            raise RecordInUse('This adjustment cannot be reviewed again.')
        if decision == PayrollAdjustment.Status.APPROVED:
            component = lock_salary_record(SalaryComponent, record.component_id)
            try:
                record.full_clean(exclude=AUDIT_FIELDS[1:])
            except DjangoValidationError as exc:
                raise ValidationError(exc.message_dict) from exc
            record.approved_type = component.type
        record.status = decision
        record.reviewed_by = request.user
        record.reviewed_at = timezone.now()
        record.modified_by = request.user.get_username()
        record.save()
        return Response(PayrollAdjustmentSerializer(record).data)


# ==============================================================================
# Payroll Reports & Payslip PDF (merged from payroll_reports.py)
# ==============================================================================

REPORT_AMOUNTS = ('gross_pay', 'total_deductions', 'net_pay')


class PayrollReportFilter(serializers.Serializer):
    month = serializers.DateField(required=False)
    currency = serializers.CharField(max_length=3, required=False)
    employee_code = serializers.CharField(max_length=40, required=False)
    export = serializers.ChoiceField(choices=['csv'], required=False)

    def validate(self, attrs):
        month = attrs.get('month')
        if month and month.day != 1:
            raise serializers.ValidationError({'month': 'Use the first calendar day of the month.'})
        if not month and not attrs.get('employee_code'):
            raise serializers.ValidationError('Choose a month or enter an employee code for salary history.')
        return attrs


def _summarize_payroll_rows(rows, fields):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[field] for field in fields)].append(row)
    result = []
    for key, items in groups.items():
        totals = {field: money(sum(Decimal(item[field]) for item in items)) for field in REPORT_AMOUNTS}
        result.append({**dict(zip(fields, key, strict=True)), 'employee_count': len(items), **totals})
    return result


def _csv_text(value):
    # Spreadsheet programs can interpret user-provided names and codes as formulas.
    return f"'{value}" if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')) else value


@method_decorator(never_cache, name='dispatch')
class PayrollReportAPIView(BaseAPIMixin, APIView):
    required_permissions = PAYROLL_DETAIL
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        filters = PayrollReportFilter(data=request.query_params)
        filters.is_valid(raise_exception=True)
        parameters = filters.validated_data
        slips = Payslip.objects.filter(payroll_run__status__in=FINALIZED).select_related('payroll_run__period').order_by(
            '-payroll_run__period__month', 'payroll_run__currency_id', 'employee_name', 'pk')
        if 'month' in parameters:
            slips = slips.filter(payroll_run__period__month=parameters['month'])
        if 'currency' in parameters:
            slips = slips.filter(payroll_run__currency_id=parameters['currency'].upper())
        if 'employee_code' in parameters:
            slips = slips.filter(employee_code__iexact=parameters['employee_code'])
        rows = [{
            'id': slip.pk, 'run_id': slip.payroll_run_id, 'status': slip.payroll_run.get_status_display(),
            'month': str(slip.payroll_run.period), 'currency': slip.payroll_run.currency_id,
            'employee_code': slip.employee_code, 'employee_name': slip.employee_name,
            'department': slip.department_name or 'Unassigned', **{field: money(getattr(slip, field)) for field in REPORT_AMOUNTS},
        } for slip in slips]
        if parameters.get('export') == 'csv':
            response = HttpResponse(content_type='text/csv; charset=utf-8')
            response['Content-Disposition'] = 'attachment; filename="payroll-report.csv"'
            writer = csv.writer(response)
            fields = ('month', 'currency', 'employee_code', 'employee_name', 'department', 'status', *REPORT_AMOUNTS)
            writer.writerow(fields)
            writer.writerows([_csv_text(row[field]) for field in fields] for row in rows)
            return response
        return Response({'summary': _summarize_payroll_rows(rows, ('month', 'currency')),
                         'departments': _summarize_payroll_rows(rows, ('month', 'currency', 'department')), 'payslips': rows})


@method_decorator(never_cache, name='dispatch')
class PayslipPDFAPIView(BaseAPIMixin, APIView):
    required_permissions = PAYROLL_DETAIL
    renderer_classes = [JSONRenderer, PDFRenderer]
    http_method_names = ['get', 'head', 'options']

    def get(self, request, pk):
        document = payslip_document(pk)
        response = FileResponse(BytesIO(render_pdf(document, 'report/payslip.html')), as_attachment=True,
                                filename=f'payslip-{pk}.pdf', content_type='application/pdf')
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store, max-age=0'
        return response
