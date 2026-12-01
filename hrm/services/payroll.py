"""Monthly payroll calculation, attendance policy deduction, workflow transitions, payments, and payslip data."""

from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256
import json

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound

from audit_log.services.services import bulk_create_with_audit, record_activity
from report.services import money as formatted_money

from .attendance import calendar_snapshot, dates, effective_policy, holiday_dates, period_calendar
from .leave_balances import (
    DAY, INACTIVE_RUNS, RESERVING_RUNS, ZERO, BalancePlan, lock_employees, post_debits,
)
from ..models import (
    ApprovedLeaveDay, Attendance, AttendancePolicy, Employee, EmployeeAttendanceStatus, EmployeeCompensation,
    EmployeeLoan, EmployeeScheduleAssignment, LeaveRequest, LoanInstallment, PayrollAdjustment, PayrollDeductionRule,
    PayrollEvent, PayrollPeriod, PayrollRun, Payslip, PayslipLine, SalaryComponent, SalaryPayment, SalaryStructureLine,
)
from .promotions import effective_history


# ==============================================================================
# Calculation & Persistence (from payroll.py)
# ==============================================================================

MONEY_PRECISION = Decimal('0.0001')
MAX_AMOUNT = Decimal('99999999999999.9999')
EARNING, DEDUCTION = SalaryComponent.Kind.EARNING, SalaryComponent.Kind.DEDUCTION
METHOD = SalaryStructureLine.CalculationMethod
ATTENDANCE = EmployeeAttendanceStatus.Code
FINALIZED = (PayrollRun.Status.APPROVED, PayrollRun.Status.PAYMENT_PROCESSING, PayrollRun.Status.PAID)
RECALCULABLE = (PayrollRun.Status.CALCULATED, PayrollRun.Status.REJECTED, PayrollRun.Status.CANCELLED)


class PayrollConflict(Exception):
    pass


class PayrollBlocked(Exception):
    def __init__(self, preview):
        self.preview = preview
        super().__init__('Resolve the payroll blockers and preview the period again.')


def overlaps(start, end):
    return Q(effective_from__lte=end) & (Q(effective_to__isnull=True) | Q(effective_to__gte=start))


def payroll_employees(start, end, currency):
    rules = SalaryStructureLine.objects.select_related('component').order_by('pk')
    deductions = PayrollDeductionRule.objects.filter(overlaps(start, start)).select_related('component').order_by('pk')
    compensation = EmployeeCompensation.objects.filter(overlaps(start, end)).select_related('salary_structure')
    compensation = compensation.prefetch_related(
        Prefetch('salary_structure__lines', queryset=rules),
        Prefetch('salary_structure__deduction_rules', queryset=deductions, to_attr='payroll_deductions'),
    )
    schedules = EmployeeScheduleAssignment.objects.filter(overlaps(start, end)).select_related('schedule')
    leave = LeaveRequest.objects.filter(status=LeaveRequest.Status.APPROVED, start_date__lte=end, end_date__gte=start).annotate(
        has_days=Exists(ApprovedLeaveDay.objects.filter(request_id=OuterRef('pk'))))
    approved_days = ApprovedLeaveDay.objects.filter(work_date__range=(start, end), request__status=LeaveRequest.Status.APPROVED)
    attendance = Attendance.objects.filter(work_date__range=(start, end))
    adjustments = PayrollAdjustment.objects.filter(
        status=PayrollAdjustment.Status.APPROVED, effective_on__range=(start, end), currency_id=currency,
    ).select_related('component').order_by('pk')
    due = LoanInstallment.objects.filter(month=start, recovered_line__isnull=True)
    loans = EmployeeLoan.objects.filter(currency_id=currency, installments__in=due).distinct().prefetch_related(
        Prefetch('installments', queryset=due, to_attr='payroll_installments'))
    employed = Q(joining_date__lte=end) & (Q(leaving_date__isnull=True) | Q(leaving_date__gte=start)) & (
        Q(is_archived=False) | Q(leaving_date__isnull=False))
    corrections = adjustments.filter(source=PayrollAdjustment.Source.CORRECTION, employee_id=OuterRef('pk'))
    designations = effective_history().filter(effective_date__lte=end)
    return Employee.all_objects.filter(employed | Exists(corrections)).select_related('department').order_by('full_name', 'pk').prefetch_related(
        Prefetch('compensation_assignments', queryset=compensation, to_attr='payroll_compensation'),
        Prefetch('schedule_assignments', queryset=schedules, to_attr='payroll_schedules'),
        Prefetch('leave_requests', queryset=leave.select_related('leave_type'), to_attr='payroll_leave'),
        Prefetch('approved_leave_days', queryset=approved_days, to_attr='payroll_approved_days'),
        Prefetch('attendance_records', queryset=attendance, to_attr='payroll_attendance'),
        Prefetch('payroll_adjustments', queryset=adjustments, to_attr='approved_payroll_adjustments'),
        Prefetch('payroll_loans', queryset=loans, to_attr='due_payroll_loans'),
        Prefetch('designation_history', queryset=designations, to_attr='payroll_designations'),
    )


def round_money(value):
    return Decimal(value).quantize(MONEY_PRECISION, rounding=ROUND_HALF_UP)


def money(value):
    return format(round_money(value), 'f')


def salary_line_amount(rule, basic_salary):
    if rule.calculation_method == METHOD.BASIC_SALARY:
        return basic_salary
    if rule.calculation_method == METHOD.FIXED:
        return rule.fixed_amount
    return basic_salary * rule.percentage / 100


def deduction_salary(compensation, basis):
    if basis == AttendancePolicy.DeductionBasis.GROSS:
        return sum((salary_line_amount(line, compensation.basic_salary) for line in compensation.salary_structure.lines.all()
                    if line.component.type == EARNING), Decimal('0'))
    return compensation.basic_salary


def attendance_inputs(employee, payable_days, holidays, divisor, result):
    """Resolve scheduled days and approved leave using the shift start date."""
    start, end = min(payable_days), max(payable_days)
    schedules = defaultdict(list)
    leave_days = defaultdict(list)
    for assignment in employee.payroll_schedules:
        for day in dates(max(start, assignment.effective_from), min(end, assignment.effective_to or end)):
            schedules[day].append(assignment.schedule)
    for leave in employee.payroll_leave:
        for day in dates(max(start, leave.start_date), min(end, leave.end_date)):
            leave_days[day].append(leave)

    attendance = {row.work_date: row.status_id for row in employee.payroll_attendance}
    flags = defaultdict(list)
    unpaid_days = []
    paid_days = []
    deduction = Decimal('0')
    for day, compensation in sorted(payable_days.items()):
        if day in holidays:
            continue
        day_text = day.isoformat()
        leaves = leave_days[day]
        if len(leaves) > 1:
            result['blockers'].append(f'Multiple approved leave requests cover {day_text}.')
            continue
        leave = leaves[0] if leaves else None
        unpaid = leave is not None and not leave.leave_type.is_paid
        day_schedules = schedules[day]
        if len(day_schedules) != 1:
            if unpaid:
                result['blockers'].append(f'Choose one work schedule for unpaid leave on {day_text}.')
            else:
                flags['Missing or overlapping work schedule'].append(day_text)
            continue
        if day.weekday() not in day_schedules[0].working_days:
            continue
        if unpaid:
            daily_amount = compensation.basic_salary / divisor
            deduction += daily_amount
            unpaid_days.append({'date': day_text, 'leave_id': leave.pk, 'schedule_id': day_schedules[0].pk,
                                'basic_salary': str(compensation.basic_salary), 'calendar_days': divisor})
        elif leave:
            paid_days.append({'date': day_text, 'leave_id': leave.pk})
        elif attendance.get(day) in (None, ATTENDANCE.UNRECORDED):
            flags['Missing attendance'].append(day_text)
        elif attendance[day] in (ATTENDANCE.ABSENT, ATTENDANCE.ON_LEAVE):
            flags['Attendance requires review'].append(day_text)

    result['warnings'] = [{'message': message, 'dates': days} for message, days in flags.items()]
    result['calculation_inputs'].update({'paid_leave_days': paid_days, 'unpaid_leave_days': unpaid_days})
    return deduction, unpaid_days


def calculate_employee(employee, start, end, currency, holidays, divisor, snapshot=None, balance_plan=None):
    start = max(start, employee.joining_date)
    end = min(end, employee.leaving_date or end)
    assignments = [row for row in employee.payroll_compensation if start <= end and row.effective_from <= end
                   and (row.effective_to is None or row.effective_to >= start)]
    currencies = {row.salary_structure.currency_id for row in assignments}
    other_currency = currencies and currency not in currencies
    if other_currency and not employee.approved_payroll_adjustments and not employee.due_payroll_loans:
        return None
    if other_currency:
        assignments = []

    result = {'employee': employee.pk, 'employee_code': employee.employee_code, 'employee_name': employee.full_name,
              'department_name': employee.department.name if employee.department_id else '',
              'blockers': [], 'warnings': [], 'lines': [], 'gross_pay': None, 'total_deductions': None, 'net_pay': None,
              'calculation_inputs': {'payable_from': start.isoformat() if start <= end and not other_currency else None,
                                     'payable_to': end.isoformat() if start <= end and not other_currency else None,
                                     'calendar_days': divisor, 'policy': 'calendar_days_basic_unpaid_leave',
                                     'warehouse_id': employee.warehouse_id}}
    if len(currencies) > 1 and not other_currency:
        result['blockers'].append('Compensation uses more than one currency in this period.')
        return result

    payable_days = {}
    components = {}
    total_assignment_days = 0
    for compensation in assignments:
        first = max(start, compensation.effective_from)
        last = min(end, compensation.effective_to or end)
        covered = (last - first).days + 1
        total_assignment_days += covered
        for day in dates(first, last):
            payable_days[day] = compensation
        structure = compensation.salary_structure
        rules = list(structure.lines.all())
        basic_rules = [rule for rule in rules if rule.calculation_method == METHOD.BASIC_SALARY]
        if len(basic_rules) != 1 or basic_rules[0].component.type != EARNING:
            result['blockers'].append(f'{structure.name} must have exactly one basic salary earning rule.')
            continue
        for rule in rules:
            component = rule.component
            monthly = salary_line_amount(rule, compensation.basic_salary)
            line = components.setdefault(component.pk, {'code': component.code, 'name': component.name,
                'type': component.type, 'amount': Decimal('0'), 'calculation_inputs': []})
            line['amount'] += monthly * covered / divisor
            line['calculation_inputs'].append({'compensation_id': compensation.pk, 'rule_id': rule.pk,
                'structure': structure.code, 'from': first.isoformat(), 'to': last.isoformat(), 'days': covered,
                'method': rule.calculation_method, 'monthly_amount': str(monthly), 'basic_salary': str(compensation.basic_salary),
                'percentage': str(rule.percentage) if rule.percentage is not None else None, 'calendar_days': divisor})
        recurring_ids = {rule.component_id for rule in rules}
        gross_monthly = sum(salary_line_amount(rule, compensation.basic_salary) for rule in rules if rule.component.type == EARNING)
        applied = set()
        for rule in structure.payroll_deductions:
            if rule.component_id in applied | recurring_ids or rule.component.type != DEDUCTION:
                result['blockers'].append(f'Conflicting deduction rules for {rule.component.name} in {structure.name}.')
                continue
            applied.add(rule.component_id)
            monthly = rule.value if rule.method == PayrollDeductionRule.Method.FIXED else gross_monthly * rule.value / 100
            line = components.setdefault(rule.component_id, {'code': rule.component.code, 'name': rule.component.name,
                'type': DEDUCTION, 'amount': Decimal('0'), 'calculation_inputs': []})
            line['amount'] += monthly * covered / divisor
            line['calculation_inputs'].append({'deduction_rule_id': rule.pk, 'reference': rule.reference, 'method': rule.method,
                'from': first.isoformat(), 'to': last.isoformat(), 'days': covered, 'calendar_days': divisor,
                'monthly_amount': str(monthly), 'rule_value': str(rule.value), 'recurring_gross': str(gross_monthly)})

    if not other_currency and len(payable_days) < (end - start).days + 1:
        result['blockers'].append('Compensation is missing for part or all of the payable period.')
    if not payable_days and employee.due_payroll_loans:
        result['blockers'].append('A due loan installment requires payable salary in the loan currency.')
    if total_assignment_days > len(payable_days):
        result['blockers'].append('Compensation assignments overlap in the payable period.')
    if result['blockers']:
        return result

    lines = list(components.values())
    if payable_days:
        last_payable_day = max(payable_days)
        assignment = next((entry for entry in employee.payroll_designations if entry.effective_date <= last_payable_day), None)
        if assignment and assignment.designation_id:
            result['designation_name'] = assignment.designation_name
            result['calculation_inputs']['designation_change_id'] = assignment.pk
        if snapshot:
            lines.extend({'type': DEDUCTION, **line} for line in attendance_policy_lines(
                employee, payable_days, snapshot, divisor, balance_plan, result, deduction_salary))
        else:
            deduction, unpaid = attendance_inputs(employee, payable_days, holidays, divisor, result)
            if unpaid:
                lines.append({'code': 'unpaid-leave', 'name': 'Approved unpaid leave', 'type': DEDUCTION,
                              'amount': deduction, 'calculation_inputs': unpaid})
        for loan in employee.due_payroll_loans:
            for installment in loan.payroll_installments:
                lines.append({'code': f'loan-{installment.pk}', 'name': f'Loan installment {loan.reference}', 'type': DEDUCTION,
                    'amount': installment.amount, 'calculation_inputs': [{'installment_id': installment.pk,
                        'loan_id': loan.pk, 'date': installment.month.isoformat(), 'reference': loan.reference}]})
    for adjustment in employee.approved_payroll_adjustments:
        if adjustment.source != PayrollAdjustment.Source.CORRECTION and adjustment.effective_on not in payable_days:
            result['blockers'].append(f'Adjustment {adjustment.pk} is outside the employee’s payable dates.')
            continue
        if adjustment.approved_type not in (EARNING, DEDUCTION):
            result['blockers'].append(f'Adjustment {adjustment.pk} is missing its approved component type.')
            continue
        lines.append({'code': adjustment.component.code, 'name': adjustment.component.name, 'type': adjustment.approved_type,
            'amount': adjustment.amount, 'calculation_inputs': [{'adjustment_id': adjustment.pk, 'source': adjustment.source,
                'date': adjustment.effective_on.isoformat(), 'reason': adjustment.reason, 'minutes': adjustment.overtime_minutes,
                'hourly_rate': str(adjustment.hourly_rate) if adjustment.hourly_rate is not None else None,
                'multiplier': str(adjustment.multiplier) if adjustment.multiplier is not None else None,
                'correction_of': adjustment.correction_of_id}]})
    gross = sum((round_money(line['amount']) for line in lines if line['type'] == EARNING), Decimal('0'))
    deductions = sum((round_money(line['amount']) for line in lines if line['type'] == DEDUCTION), Decimal('0'))
    if deductions > gross:
        result['blockers'].append('Deductions exceed gross pay.')
    if max(gross, deductions) > MAX_AMOUNT:
        result['blockers'].append('The calculated amounts exceed the supported payroll precision.')
    for line in lines:
        line['amount'] = money(line['amount'])
    result.update(lines=lines, gross_pay=money(gross), total_deductions=money(deductions), net_pay=money(gross - deductions))
    return result


def proposed_snapshot(month):
    frozen = period_calendar(month)
    if frozen:
        return frozen
    policy = effective_policy(month)
    return calendar_snapshot(month, policy) if policy else {}


def attendance_run_conflicts(employees, month, currency):
    by_id = {employee.pk: employee for employee in employees}
    other = Payslip.objects.filter(employee_id__in=by_id).exclude(
        payroll_run__status__in=INACTIVE_RUNS).exclude(payroll_run__period__month=month, payroll_run__currency_id=currency)
    conflicts = defaultdict(list)
    settled = defaultdict(set)
    for employee_id, saved_month, state, inputs in other.values_list(
        'employee_id', 'payroll_run__period__month', 'payroll_run__status', 'calculation_inputs',
    ):
        if saved_month < month and state in FINALIZED and inputs.get('payable_from'):
            settled[employee_id].add(saved_month)
        if 'attendance_summary' not in inputs:
            continue
        if saved_month == month:
            conflicts[employee_id].append('An attendance payroll already exists for this employee and month in another currency.')
        elif saved_month > month:
            conflicts[employee_id].append(f'A later payroll exists for {saved_month:%Y-%m}. Process payroll in month order.')
        elif state in RESERVING_RUNS:
            conflicts[employee_id].append(f'Resolve the earlier payroll draft for {saved_month:%Y-%m} first.')

    first_policy = AttendancePolicy.objects.order_by('effective_from').values_list('effective_from', flat=True).first()
    if first_policy is None or month <= first_policy:
        return conflicts
    history = EmployeeCompensation.objects.filter(employee_id__in=by_id, effective_from__lt=month).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=first_policy)).order_by('employee_id', 'effective_from')
    prior_end = month - timedelta(days=1)
    for assignment in history:
        employee = by_id[assignment.employee_id]
        if conflicts.get(employee.pk):
            continue
        begin = max(assignment.effective_from, first_policy, employee.joining_date)
        end = min(assignment.effective_to or prior_end, employee.leaving_date or prior_end, prior_end)
        if begin > end:
            continue
        required = begin.replace(day=1)
        while required <= end:
            if required not in settled[employee.pk]:
                conflicts[employee.pk].append(f'Finalize the earlier payroll for {required:%Y-%m} before this period.')
                break
            required = (required.replace(day=28) + timedelta(days=4)).replace(day=1)
    return conflicts


def preview_payroll(month, currency, *, snapshot=None):
    divisor = monthrange(month.year, month.month)[1]
    end = month.replace(day=divisor)
    snapshot = proposed_snapshot(month) if snapshot is None else snapshot
    holidays = defaultdict(set) if snapshot else holiday_dates(month, end)
    employees = list(payroll_employees(month, end, currency))
    employee_ids = [employee.pk for employee in employees]
    balance_plan = BalancePlan(employee_ids, {month.year}, excluding=(month, currency)) if snapshot else None
    conflicts = attendance_run_conflicts(employees, month, currency) if snapshot else {}

    with localcontext() as context:
        context.prec = 50
        slips = []
        for employee in employees:
            result = calculate_employee(employee, month, end, currency, holidays[None] | holidays[employee.warehouse_id],
                                        divisor, snapshot, balance_plan)
            if result is not None:
                if 'attendance_summary' in result['calculation_inputs']:
                    result['blockers'].extend(conflicts.get(employee.pk, ()))
                slips.append(result)
        blockers = [] if slips else ['There are no eligible employees for this period and currency.']
        if snapshot and PayrollRun.objects.filter(period__month=month, status__in=FINALIZED, period__attendance_snapshot={}).exists():
            blockers.append('This period already has approved payroll without a frozen attendance calendar. Start the policy in a later month.')
        can_calculate = not blockers and not any(slip['blockers'] for slip in slips)
        preview = {'month': month.isoformat(), 'currency': currency, 'payslips': slips,
                   'blockers': blockers, 'can_calculate': can_calculate}
        if snapshot:
            preview['attendance_snapshot_digest'] = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        preview['preview_token'] = sha256(json.dumps(preview, sort_keys=True).encode()).hexdigest() if can_calculate else None
    return preview


def save_payslips(run, rows, username):
    run.payslips.all().delete()
    slips = []
    for row in rows:
        fields = {key: value for key, value in row.items() if key not in ('employee', 'lines', 'blockers')}
        slips.append(Payslip(payroll_run=run, employee_id=row['employee'], create_by=username, modified_by=username, **fields))
    bulk_create_with_audit(Payslip.objects, slips)
    lines = [PayslipLine(payslip=slip, create_by=username, modified_by=username, **line)
             for slip, row in zip(slips, rows, strict=True) for line in row['lines']]
    bulk_create_with_audit(PayslipLine.objects, lines)

    # SQLite can round high-precision decimals. Roll back the full run if a stored amount changed.
    amounts = {slip.pk: (Decimal(slip.gross_pay), Decimal(slip.total_deductions), Decimal(slip.net_pay)) for slip in slips}
    line_amounts = {line.pk: Decimal(line.amount) for line in lines}
    for pk, gross, deductions, net in run.payslips.values_list('pk', 'gross_pay', 'total_deductions', 'net_pay'):
        if amounts[pk] != (gross, deductions, net):
            raise PayrollConflict('The database could not store the calculated amounts exactly.')
    for pk, value in PayslipLine.objects.filter(payslip__payroll_run=run).values_list('pk', 'amount'):
        if line_amounts[pk] != value:
            raise PayrollConflict('The database could not store the calculated amounts exactly.')


@transaction.atomic
def save_payroll(month, currency, token, actor):
    # The first write serializes SQLite calculations and salary changes during this transaction.
    PayrollPeriod.objects.filter(month=month).update(month=F('month'))
    username = actor.get_username()
    period, _ = PayrollPeriod.objects.get_or_create(month=month, defaults={'create_by': username, 'modified_by': username})
    existing = PayrollRun.objects.select_for_update().filter(period=period, currency_id=currency).first()
    if existing and existing.status not in RECALCULABLE:
        if period.attendance_snapshot and existing.input_digest == token:
            return existing, False
        raise PayrollConflict('This payroll run is locked.')

    policy = None if period.attendance_snapshot else effective_policy(month)
    if policy or period.attendance_snapshot:
        lock_employees(Employee.all_objects.filter(joining_date__lte=period.end_date).filter(
            Q(leaving_date__isnull=True) | Q(leaving_date__gte=month)).order_by().values('pk'))
    snapshot = period.attendance_snapshot or (calendar_snapshot(month, policy) if policy else {})
    preview = preview_payroll(month, currency, snapshot=snapshot)
    if not preview['can_calculate']:
        raise PayrollBlocked(preview)
    if token != preview['preview_token']:
        raise PayrollConflict('Payroll inputs have changed. Preview this period again before calculating.')
    if existing and existing.status == PayrollRun.Status.CALCULATED and existing.input_digest == token:
        return existing, False

    if snapshot and not period.attendance_snapshot:
        period.attendance_snapshot = snapshot
        period.attendance_frozen_at = timezone.now()
        period.modified_by = username
        period.save(update_fields=['attendance_snapshot', 'attendance_frozen_at', 'modified_by', 'updated_at'])
    run = existing or PayrollRun(period=period, currency_id=currency, create_by=username)
    run.status = PayrollRun.Status.CALCULATED
    run.reviewed_at = None
    run.reviewed_by = None
    run.calculated_at = timezone.now()
    run.calculated_by = actor
    run.input_digest = token
    run.modified_by = username
    run.save()
    save_payslips(run, preview['payslips'], username)
    PayrollEvent.objects.create(run=run, actor=actor, action='recalculated' if existing else 'calculated')
    return run, existing is None


# ==============================================================================
# Attendance & Penalty Policy (from payroll_attendance.py)
# ==============================================================================

HALF_DAY = Decimal('0.50')


def classify_days(employee, payable_days, calendar, threshold, result):
    approvals = {row.work_date: row for row in employee.payroll_approved_days}
    attendance = {row.work_date: row for row in employee.payroll_attendance}
    date_keys = {day.isoformat() for day in payable_days}
    for day in approvals.keys() & payable_days.keys():
        if day.isoformat() not in calendar:
            result['blockers'].append(f'Approved leave on {day} does not match the payroll calendar.')
    for leave in employee.payroll_leave:
        if not leave.has_days and any(leave.start_date <= date.fromisoformat(day) <= leave.end_date
                                     for day in date_keys & calendar.keys()):
            result['blockers'].append(f'Reconcile legacy leave request #{leave.pk} before calculating payroll.')
    flags = defaultdict(list)
    days = {}
    for day, _ in sorted(payable_days.items()):
        day_text = day.isoformat()
        shift = calendar.get(day_text)
        if shift is None:
            continue
        if shift.get('conflict'):
            result['blockers'].append(f'Reconcile overlapping work schedules on {day}.')
            continue
        row = attendance.get(day)
        leave = approvals.get(day)
        info = {'date': day_text, 'shift': shift, 'attendance_id': row.pk if row else None,
                'attendance_status': row.status_id if row else None,
                'leave_id': leave.request_id if leave else None, 'paid_leave': leave.is_paid if leave else None,
                'attended': False, 'late': False, 'early': False}
        days[day] = info
        if leave:
            continue
        if row is None or not row.check_in:
            label = 'Missing attendance' if row is None or row.status_id == ATTENDANCE.UNRECORDED else 'Attendance requires review'
            flags[label].append(day_text)
            continue
        if row.is_late is None or row.scheduled_start is None or row.scheduled_end is None:
            result['blockers'].append(f'Review and re-save the unclassified attendance record on {day}.')
            continue
        info.update(attended=True, late=row.is_late, shift=row.schedule_snapshot,
                    scheduled_start=row.scheduled_start.isoformat(), scheduled_end=row.scheduled_end.isoformat(),
                    check_in=row.check_in.isoformat(), check_out=row.check_out.isoformat() if row.check_out else None)
        if row.check_out is None or row.check_out < row.check_in:
            flags['Missing or invalid checkout'].append(day_text)
        else:
            info['early'] = row.scheduled_end - row.check_out >= timedelta(minutes=threshold)
    result['warnings'] = [{'message': message, 'dates': dates} for message, dates in flags.items()]
    return days


def attendance_policy_lines(employee, payable_days, snapshot, calendar_days, plan, result, deduction_salary):
    policy = snapshot['policy']
    calendar = snapshot['employees'].get(str(employee.pk))
    if calendar is None:
        result['blockers'].append('This employee is missing from the frozen payroll calendar.')
        return []
    working_days = sum(not shift.get('conflict') for shift in calendar.values())
    days = classify_days(employee, payable_days, calendar, policy['early_leave_threshold_minutes'], result)
    late_marks = sum(info['late'] for info in days.values())
    chargeable = max(0, late_marks - policy['monthly_late_allowance'])
    late_days = Decimal(chargeable // policy['late_marks_per_leave_day'])
    early_days = sum((HALF_DAY for info in days.values() if info['early']), ZERO)
    penalties = late_days + early_days
    uncovered_penalties, covered = {}, ZERO
    coverage = []
    day_type = policy['penalty_leave_type_id']
    for day, info in reversed(days.items()):
        if not penalties:
            break
        if not info['attended']:
            continue
        assigned = min(penalties, DAY)
        uncovered = assigned
        if day_type:
            try:
                entries, uncovered = plan.debit(employee.pk, day_type, day, assigned)
            except ValidationError as exc:
                result['blockers'].extend(exc.messages)
                break
            coverage.extend(entries)
        info.update(penalty_days=str(assigned), covered_days=str(assigned - uncovered), unpaid_penalty_days=str(uncovered))
        covered += assigned - uncovered
        if uncovered:
            uncovered_penalties[day] = uncovered
        penalties -= assigned

    paid_leave = [{'date': info['date'], 'leave_id': info['leave_id']} for info in days.values() if info['paid_leave']]
    unpaid_leave = {day: DAY for day, info in days.items() if info['paid_leave'] is False}
    absences = {day: DAY for day, info in days.items() if policy['deduct_absences'] and info['paid_leave'] is None
                and not info['attended'] and info['attendance_status'] in (None, ATTENDANCE.UNRECORDED, ATTENDANCE.ABSENT)}
    divisor = working_days if policy['deduction_divisor'] == AttendancePolicy.DeductionDivisor.WORKING else calendar_days
    deduction_lines = []
    for code, name, charges in (
        ('unpaid-leave', 'Approved unpaid leave', unpaid_leave),
        ('attendance-absence', 'Unpaid absence', absences),
        ('attendance-penalty', 'Uncovered attendance penalties', uncovered_penalties),
    ):
        inputs = []
        amount = ZERO
        for day, unpaid in sorted(charges.items()):
            salary = deduction_salary(payable_days[day], policy['deduction_basis'])
            amount += salary * unpaid / divisor if divisor else ZERO
            info = days[day]
            info['unpaid_days'] = str(unpaid)
            inputs.append({'date': info['date'], 'leave_id': info['leave_id'], 'days': str(unpaid),
                           'salary_basis': str(salary), 'divisor': divisor})
        if inputs:
            deduction_lines.append({'code': code, 'name': name, 'amount': amount, 'calculation_inputs': inputs})

    result['calculation_inputs'].update({
        'policy': 'attendance_policy',
        'attendance_policy': policy,
        'attendance_summary': {'working_days': len(days), 'late_marks': late_marks, 'late_penalty_days': str(late_days),
            'early_penalty_days': str(early_days), 'covered_days': str(covered),
            'unpaid_days': str(sum(unpaid_leave.values(), ZERO) + sum(absences.values(), ZERO) + sum(uncovered_penalties.values(), ZERO))},
        'attendance_days': list(days.values()), 'leave_coverage': coverage, 'paid_leave_days': paid_leave,
        'unpaid_leave_days': [{'date': day.isoformat(), 'leave_id': days[day]['leave_id']} for day in unpaid_leave],
    })
    return deduction_lines


# ==============================================================================
# Workflow, Payments & Loan Recovery (from payroll_workflow.py)
# ==============================================================================

RUN = PayrollRun.Status
PAYMENT = SalaryPayment.Status
RUN_ACTIONS = {
    'review': ({RUN.CALCULATED}, RUN.REVIEWED, 'reviewed'),
    'return': ({RUN.REVIEWED}, RUN.CALCULATED, 'returned'),
    'reject': ({RUN.CALCULATED, RUN.REVIEWED}, RUN.REJECTED, 'rejected'),
    'cancel': ({RUN.CALCULATED, RUN.REVIEWED, RUN.REJECTED}, RUN.CANCELLED, 'cancelled'),
    'approve': ({RUN.REVIEWED}, RUN.APPROVED, 'approved'),
}


def lock_run(pk):
    # The write serializes payment reservations and status transitions on SQLite.
    PayrollPeriod.objects.filter(runs__pk=pk).update(month=F('month'))
    rows = PayrollRun.objects.filter(pk=pk)
    if not rows.update(updated_at=F('updated_at')):
        raise NotFound('Payroll run not found.')
    return rows.select_related('period').get()


def record_event(run, actor, action, note='', **data):
    PayrollEvent.objects.create(run=run, actor=actor, action=action, note=note, data=data)


def payments_by_slip(run):
    paid = {}
    pending = {}
    for slip_id, status, amount in SalaryPayment.objects.filter(payslip__payroll_run=run).exclude(
        status=PAYMENT.FAILED,
    ).values_list('payslip_id', 'status', 'amount'):
        bucket = paid if status == PAYMENT.SUCCEEDED else pending
        bucket[slip_id] = bucket.get(slip_id, Decimal('0')) + amount
    return paid, pending


def recover_installments(slip, actor):
    for line in slip.lines.all():
        for inputs in line.calculation_inputs:
            installment_id = inputs.get('installment_id')
            if installment_id:
                updated = LoanInstallment.objects.filter(pk=installment_id, loan__employee_id=slip.employee_id,
                    loan__currency_id=slip.payroll_run.currency_id, month=slip.payroll_run.period.month,
                    amount=line.amount, recovered_line__isnull=True).update(
                        recovered_line=line, recovered_at=timezone.now(), updated_at=timezone.now())
                if not updated and not LoanInstallment.objects.filter(pk=installment_id, recovered_line=line).exists():
                    raise PayrollConflict('A loan installment changed after payroll approval.')
                if updated:
                    record_activity(LoanInstallment.objects.get(pk=installment_id), 'recovered', actor=actor)


@transaction.atomic
def transition_run(pk, action, actor, note=''):
    run = lock_run(pk)
    if run.period.attendance_snapshot:
        if action == 'approve' and run.status in FINALIZED:
            return run
        lock_employees(run.payslips.order_by().values('employee_id'))
    allowed, destination, event = RUN_ACTIONS[action]
    if run.status not in allowed:
        raise PayrollConflict('This action is unavailable for the current payroll status.')
    if action in ('review', 'approve'):
        current = preview_payroll(run.period.month, run.currency_id)
        if not current['can_calculate'] or current['preview_token'] != run.input_digest:
            raise PayrollConflict('Payroll inputs have changed. Return the run to calculation and recalculate it.')
    run.status = destination
    run.modified_by = actor.get_username()
    if action == 'review':
        run.reviewed_by = actor
        run.reviewed_at = timezone.now()
    elif action == 'return':
        run.reviewed_by = None
        run.reviewed_at = None
    elif action == 'approve':
        run.approved_by = actor
        run.approved_at = timezone.now()
    run.save()
    record_event(run, actor, event, note)
    if action == 'approve':
        if run.period.attendance_snapshot:
            for slip in run.payslips.select_related('payroll_run').order_by('employee_id'):
                post_debits(slip.calculation_inputs.get('leave_coverage', ()), actor.get_username(), payslip=slip)
        for slip in run.payslips.filter(net_pay=0):
            recover_installments(slip, actor)
        if not run.payslips.filter(net_pay__gt=0).exists():
            run.status = RUN.PAID
            run.save(update_fields=['status', 'updated_at'])
            record_event(run, actor, 'paid', 'No cash payment was due.')
    return run


@transaction.atomic
def create_payment(run_id, actor, *, payslip, amount, method, request_key):
    run = lock_run(run_id)
    existing = SalaryPayment.objects.filter(request_key=request_key).first()
    if existing:
        if (existing.payslip_id, existing.amount, existing.method) != (payslip, amount, method) or not run.payslips.filter(pk=payslip).exists():
            raise PayrollConflict('This payment request key was already used for different details.')
        return existing, False
    if run.status not in (RUN.APPROVED, RUN.PAYMENT_PROCESSING):
        raise PayrollConflict('Salary payments require an approved run with an outstanding balance.')
    slip = Payslip.objects.filter(payroll_run=run, pk=payslip).first()
    if slip is None:
        raise NotFound('Payslip not found in this payroll run.')
    reserved = slip.payments.exclude(status=PAYMENT.FAILED).values_list('amount', flat=True)
    if sum(reserved, amount) > slip.net_pay:
        raise PayrollConflict('This amount exceeds the unpaid balance after pending attempts.')
    username = actor.get_username()
    payment = SalaryPayment.objects.create(payslip=slip, amount=amount, method=method, request_key=request_key,
                                          create_by=username, modified_by=username)
    payment.refresh_from_db(fields=['amount'])
    if payment.amount != amount:
        raise PayrollConflict('The database could not record this payment amount exactly.')
    if run.status == RUN.APPROVED:
        run.status = RUN.PAYMENT_PROCESSING
        run.modified_by = username
        run.save(update_fields=['status', 'modified_by', 'updated_at'])
    record_event(run, actor, 'payment_started', payment_id=payment.pk, amount=str(amount))
    return payment, True


@transaction.atomic
def resolve_payment(run_id, payment_id, actor, status, reference='', paid_on=None, failure_reason=''):
    run = lock_run(run_id)
    payment = SalaryPayment.objects.select_related('payslip__payroll_run__period').filter(
        pk=payment_id, payslip__payroll_run=run,
    ).first()
    if payment is None:
        raise NotFound('Payment not found in this payroll run.')
    if payment.status != PAYMENT.PENDING:
        if (payment.status, payment.reference, payment.paid_on, payment.failure_reason) == (status, reference, paid_on, failure_reason):
            return payment
        raise PayrollConflict('This payment attempt already has a recorded outcome.')
    if run.status != RUN.PAYMENT_PROCESSING:
        raise PayrollConflict('This payroll run cannot receive a payment outcome.')
    if status == PAYMENT.SUCCEEDED and payment.payslip.payments.filter(status=PAYMENT.SUCCEEDED, reference=reference).exists():
        raise PayrollConflict('This payment reference already succeeded for the payslip.')
    payment.status = status
    payment.reference = reference
    payment.paid_on = paid_on
    payment.failure_reason = failure_reason
    payment.resolved_by = actor
    payment.resolved_at = timezone.now()
    payment.modified_by = actor.get_username()
    payment.save()
    record_event(run, actor, f'payment_{status}', failure_reason, payment_id=payment.pk, reference=reference)
    if status == PAYMENT.SUCCEEDED:
        paid, _ = payments_by_slip(run)
        if paid[payment.payslip_id] == payment.payslip.net_pay:
            recover_installments(payment.payslip, actor)
        if all(paid.get(pk, 0) == net for pk, net in run.payslips.values_list('pk', 'net_pay')):
            run.status = RUN.PAID
            run.modified_by = actor.get_username()
            run.save(update_fields=['status', 'modified_by', 'updated_at'])
            record_event(run, actor, 'paid')
    return payment


# ==============================================================================
# Payslip Document (from payroll_reports.py)
# ==============================================================================

def payslip_document(pk):
    with transaction.atomic():
        slip = get_object_or_404(Payslip.objects.filter(payroll_run__status__in=FINALIZED).select_related(
            'payroll_run__period', 'payroll_run__approved_by',
        ).prefetch_related('lines'), pk=pk)
        run = slip.payroll_run
        return {
            'company': {'name': 'eManager', 'address': '', 'logo_path': '', **getattr(settings, 'REPORT_COMPANY', {})},
            'number': f'PS-{slip.pk}', 'employee': slip.employee_name, 'employee_code': slip.employee_code,
            'department': slip.department_name, 'designation': slip.designation_name,
            'month': run.period.month.strftime('%B %Y'), 'currency': run.currency_id,
            'status': run.get_status_display(), 'generated_at': timezone.localtime().strftime('%d %b %Y, %H:%M %Z'),
            'approved_by': run.approved_by.get_username() if run.approved_by_id else '',
            'attendance': slip.calculation_inputs.get('attendance_summary'),
            'rows': [{'name': line.name, 'code': line.code, 'type': line.get_type_display(),
                      'amount': formatted_money(line.amount)} for line in slip.lines.all()],
            'totals': [('Gross earnings', formatted_money(slip.gross_pay)),
                       ('Total deductions', formatted_money(slip.total_deductions)), ('Net pay', formatted_money(slip.net_pay))],
        }
