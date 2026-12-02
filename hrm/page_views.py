from calendar import day_name
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from account.page_views import ProtectedAccountPageView
from common.csv_files import MAX_CSV_ROWS
from .api_views import DesignationHistorySerializer, history_queryset
from .catalog import RESOURCE_MAP
from .models import Employee, EmployeeAttendanceStatus, LeaveRequest, PayrollAdjustment, PayrollRun, SalaryPayment
from .permissions import (
    ALLOCATE_LEAVE_BALANCES, CORRECT_PROMOTIONS, NOTICE_PUBLISH_PERMISSIONS, NOTICE_REMOVE_PERMISSIONS,
    PAYROLL_CALCULATE, PAYROLL_DETAIL, PAYROLL_REVIEW_ADJUSTMENT, RECORD_PROMOTIONS, REVIEW_LEAVE_PERMISSION,
    VIEW_PROMOTIONS, can_apply_for_leave, can_view_leave_balances, can_view_notices, leave_requests_for_user,
)
from .services.promotions import HISTORY, business_date
from .services.payroll import RECALCULABLE, RUN_ACTIONS


class NoticeBoardPageView(ProtectedAccountPageView):
    template_name = 'hrm/notices.html'

    def has_permission(self):
        return can_view_notices(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context.update(
            page_section='hrm', page_label='Notices', hrm_key='notices',
            list_api_url=reverse('hrm:notice-list'),
            options_api_url=reverse('hrm:notice-options') if user.has_perms(NOTICE_PUBLISH_PERMISSIONS) else '',
            remove_api_template=reverse('hrm:notice-remove', args=[0]) if user.has_perms(NOTICE_REMOVE_PERMISSIONS) else '',
        )
        return context


class HRMPageView(ProtectedAccountPageView):
    resource_key = None
    mode = 'list'

    @property
    def resource(self):
        if self.resource_key not in RESOURCE_MAP:
            raise ImproperlyConfigured('Declare a registered HRM resource.')
        return RESOURCE_MAP[self.resource_key]

    def get_permission_required(self):
        permissions = [self.resource.permission('view')]
        if self.mode in ('add', 'import'):
            permissions.append(self.resource.permission('add'))
        elif self.mode == 'edit':
            permissions.append(self.resource.permission('change'))
        return permissions

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        resource, user = self.resource, self.request.user
        context.update({
            'resource': resource, 'page_section': 'hrm', 'section_label': 'HRM',
            'hrm_key': resource.key, 'hrm_group': resource.group, 'page_mode': self.mode,
            'page_label': f'{resource.singular.capitalize()} list',
            'list_url': reverse(f'hrm_pages:{resource.key}-list'),
            'add_url': reverse(f'hrm_pages:add-{resource.key}'),
            'list_api_url': reverse(f'hrm:{resource.key}-list-view'),
            'can_add': user.has_perm(resource.permission('add')),
            'can_delete': resource.key != 'attendance-policy' and user.has_perm(resource.permission('delete')),
            'list_description': f'Your {resource.plural}, in one place.',
            'columns': [{'key': key, 'label': label, 'type': kind} for key, label, kind in resource.columns],
        })
        if resource.key == 'leave-request':
            context.update({
                'can_add': can_apply_for_leave(user), 'can_delete': False, 'add_label': 'Apply for leave',
                'view_url_template': reverse('hrm_pages:leave-request-detail', args=[0]),
            })
            context['columns'].append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
            return context
        if resource.key == 'payroll-run':
            context.update(can_add=user.has_perms(PAYROLL_CALCULATE), can_delete=False, add_label='Calculate payroll')
            if user.has_perms(PAYROLL_DETAIL):
                context['view_url_template'] = reverse('hrm_pages:payroll-run-detail', args=[0])
                context['columns'].append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
            return context
        if resource.key == 'employee':
            context.update({'soft_delete': True,
                            'soft_delete_description': 'The employee record will be retained.'})
        can_change = user.has_perm(resource.permission('change'))
        if resource.key in ('employee', 'payroll-adjustment') or can_change or context['can_delete']:
            context['columns'].append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
        if resource.key == 'employee':
            context['view_url_template'] = reverse('hrm_pages:employee-detail', args=[0])
        if resource.key == 'payroll-adjustment':
            context['view_url_template'] = reverse('hrm_pages:payroll-adjustment-detail', args=[0])
            context['edit_disabled_field'] = 'is_locked'
            context['delete_disabled_field'] = 'is_locked'
        if resource.key == 'loan-installment':
            context.update(edit_disabled_field='recovered', delete_disabled_field='recovered')
        if can_change:
            context['edit_url_template'] = reverse(f'hrm_pages:edit-{resource.key}', args=[0])
        if context['can_delete']:
            context['delete_url_template'] = reverse(f'hrm:{resource.key}-detail', args=[0])
        return context


class HRMListPageView(HRMPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.resource_key == 'attendance' and context['can_add']:
            context.update(secondary_url=reverse('hrm_pages:import-attendance'), secondary_label='Import CSV')
        return context


class AttendanceImportPageView(HRMPageView):
    template_name = 'inventory/add.html'
    resource_key = 'attendance'
    mode = 'import'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            page_label='Import attendance', form_heading='Import attendance', save_label='Import attendance',
            form_description='Upload a CSV to create attendance records for multiple employees or dates.',
            fields_template='hrm/fields/attendance_import.html', create_api_url=reverse('hrm:attendance-import'),
            max_csv_rows=f'{MAX_CSV_ROWS:,}', attendance_timezone=timezone.get_current_timezone_name(),
        )
        return context


class LeaveBalanceListPageView(ProtectedAccountPageView):
    template_name = 'hrm/leave_balances.html'

    def has_permission(self):
        return can_view_leave_balances(self.request.user)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='hrm', section_label='HRM', hrm_group='leave', hrm_key='leave-balance',
            page_label='Leave balances', resource={'plural': 'leave balances'}, today=timezone.localdate(),
            list_api_url=reverse('hrm:leave-balance-list'),
            list_description='Available days account for existing approvals and payroll reservations.',
            secondary_url=reverse('hrm_pages:allocate-leave-balances')
            if self.request.user.has_perms(ALLOCATE_LEAVE_BALANCES) else '', secondary_label='Allocate quotas',
            columns=[{'key': key, 'label': label, 'type': 'text'} for key, label in (
                ('employee_name', 'Employee'), ('employee_code', 'Code'), ('leave_type_name', 'Leave type'),
                ('annual_quota_days', 'Annual quota'), ('annual_used_days', 'Annual used'), ('carried_days', 'Carried days'),
                ('carry_used_days', 'Carry used'), ('carry_status', 'Carry status'), ('reserved_days', 'Reserved'),
                ('available_days', 'Available'),
            )], **kwargs,
        )


class LeaveBalanceAllocationPageView(ProtectedAccountPageView):
    template_name = 'inventory/add.html'
    permission_required = ALLOCATE_LEAVE_BALANCES

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='hrm', section_label='HRM', hrm_group='leave', hrm_key='leave-balance',
            page_label='Allocate leave quotas', form_heading='Allocate leave quotas', save_label='Allocate quotas',
            form_description='Allocate annual quotas for eligible employees and active paid leave types.',
            resource={'singular': 'leave allocation', 'plural': 'leave balances'}, year=timezone.localdate().year,
            fields_template='hrm/fields/leave_allocation.html', list_url=reverse('hrm_pages:leave-balance-list'),
            create_api_url=reverse('hrm:allocate-leave-balances'), **kwargs,
        )


class PayrollCalculationPageView(HRMPageView):
    template_name = 'hrm/payroll_calculation.html'
    resource_key = 'payroll-run'
    mode = 'add'

    def get_permission_required(self):
        return PAYROLL_CALCULATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_label': 'Calculate payroll', 'preview_api_url': reverse('hrm:payroll-run-preview'),
            'calculate_api_url': reverse('hrm:payroll-run-calculate'),
            'options_api_url': reverse('hrm:payroll-run-options'),
            'detail_url_template': reverse('hrm_pages:payroll-run-detail', args=[0]),
            'initial_month': self.request.GET.get('month', timezone.localdate().strftime('%Y-%m')),
            'initial_currency': self.request.GET.get('currency', settings.INVENTORY_BASE_CURRENCY),
        })
        return context


class PayrollRunDetailPageView(HRMPageView):
    template_name = 'hrm/payroll_run_detail.html'
    resource_key = 'payroll-run'
    mode = 'detail'

    def get_permission_required(self):
        return PAYROLL_DETAIL

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        run = get_object_or_404(PayrollRun.objects.select_related('period'), pk=self.kwargs['pk'])
        context.update(page_label='Payroll run', detail_api_url=reverse('hrm:payroll-run-detail', args=[run.pk]), run=run)
        context.update({
            'transition_urls': {key: reverse(f'hrm:payroll-run-{key}', args=[run.pk]) for key in RUN_ACTIONS},
            'create_payment_url': reverse('hrm:salary-payment-create', args=[run.pk]),
            'resolve_payment_template': reverse('hrm:salary-payment-resolve', args=[run.pk, 0]),
            'payslip_pdf_template': reverse('report:payslip-pdf', args=[0]),
            'payment_methods': SalaryPayment.Method.choices, 'today': timezone.localdate().isoformat(),
        })
        if context['can_add'] and run.status in RECALCULABLE:
            parameters = urlencode({'month': run.period.month.strftime('%Y-%m'), 'currency': run.currency_id})
            context['recalculate_url'] = f"{context['add_url']}?{parameters}"
        return context


class PayrollAdjustmentDetailPageView(HRMPageView):
    template_name = 'hrm/payroll_adjustment_detail.html'
    resource_key = 'payroll-adjustment'
    mode = 'detail'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        adjustment = get_object_or_404(PayrollAdjustment, pk=self.kwargs['pk'])
        context.update(adjustment=adjustment, page_label='Payroll adjustment',
            detail_api_url=reverse('hrm:payroll-adjustment-detail', args=[adjustment.pk]),
            review_api_url=reverse('hrm:payroll-adjustment-review', args=[adjustment.pk])
            if self.request.user.has_perms(PAYROLL_REVIEW_ADJUSTMENT) else '')
        return context


class PayrollReportPageView(ProtectedAccountPageView):
    template_name = 'hrm/payroll_report.html'
    permission_required = PAYROLL_DETAIL

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_section='hrm', hrm_group='salary', hrm_key='payroll-report', page_label='Payroll reports',
            report_api_url=reverse('hrm:payroll-report'), month_default=timezone.localdate().strftime('%Y-%m'),
            currency_default=settings.INVENTORY_BASE_CURRENCY)
        return context


class EmployeeDetailPageView(HRMPageView):
    template_name = 'hrm/employee_detail.html'
    resource_key = 'employee'
    mode = 'detail'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        employee = get_object_or_404(Employee, pk=self.kwargs['pk'])
        context.update({
            'page_label': 'Employee details',
            'detail_api_url': reverse('hrm:employee-detail', args=[employee.pk]),
        })
        if self.request.user.has_perm('hrm.change_employee'):
            context['edit_url'] = reverse('hrm_pages:edit-employee', args=[employee.pk])
        if self.request.user.has_perm(VIEW_PROMOTIONS):
            context['promotion_url'] = reverse('hrm_pages:promotion-list') + '?' + urlencode({'employee_id': employee.pk})
        return context


class HRMAddPageView(HRMPageView):
    template_name = 'inventory/add.html'
    mode = 'add'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        resource = self.resource
        employee = resource.key == 'employee'
        heading = f'Add {resource.singular}'
        today = timezone.localdate().isoformat()
        lookup_fields = ('lookup', 'work_schedule', 'leave_type', 'salary_component', 'salary_structure')
        context.update({
            'page_label': heading, 'form_heading': heading, 'save_label': heading,
            'create_api_url': reverse(f'hrm:{resource.key}-list'),
            'fields_template': f'hrm/fields/{resource.fields}.html',
            'form_description': 'Enter employment details and a work contact.' if employee else
                                f'Create a new {resource.singular} for your team.',
            'options_api_url': reverse(f'hrm:{resource.key}-options') if resource.has_options else '',
            'can_link_user': self.request.user.has_perm('auth.change_user'),
            'joining_date_default': today, 'today': today,
            'weekday_names': day_name,
            'attendance_status_default': EmployeeAttendanceStatus.Code.UNRECORDED,
            'attendance_timezone': timezone.get_current_timezone_name(),
            'code_maxlength': resource.model._meta.get_field('code').max_length
                              if resource.fields in lookup_fields else None,
            'name_maxlength': resource.model._meta.get_field('name').max_length
                              if resource.fields in (*lookup_fields, 'holiday') else None,
        })
        if resource.key in ('salary-structure', 'payroll-adjustment', 'employee-loan'):
            context['currency_default'] = settings.INVENTORY_BASE_CURRENCY
        return context


class HRMEditPageView(HRMAddPageView):
    mode = 'edit'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        target = get_object_or_404(self.resource.model, pk=self.kwargs['pk'])
        heading = f'Edit {self.resource.singular}'
        context.update({
            'page_label': heading, 'form_heading': heading, 'save_label': 'Save changes',
            'form_method': 'PATCH', 'lock_code': self.resource_key != 'employee',
            'create_api_url': reverse(f'hrm:{self.resource.key}-update', args=[target.pk]),
            'detail_api_url': reverse(f'hrm:{self.resource.key}-detail', args=[target.pk]),
            'form_description': f'Update your {self.resource.singular} details.',
        })
        if self.resource.has_options:
            context['options_api_url'] = reverse(f'hrm:{self.resource.key}-edit-options', args=[target.pk])
        if isinstance(target, PayrollAdjustment):
            context['readonly_field'] = 'is_locked'
            context['readonly_message'] = 'Only draft adjustments can be edited. Open the adjustment to review its status.'
        if isinstance(target, Employee):
            if target.user_id and target.user.is_superuser and not self.request.user.is_superuser:
                context['can_link_user'] = False
        return context


class LeaveRequestListPageView(HRMListPageView):
    resource_key = 'leave-request'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.has_perm('hrm.view_leavetype'):
            context['secondary_url'] = reverse('hrm_pages:leave-type-list')
            context['secondary_label'] = 'Manage leave types'
        return context


class LeaveApplyPageView(HRMAddPageView):
    resource_key = 'leave-request'

    def has_permission(self):
        return can_apply_for_leave(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_label': 'Apply for leave', 'form_heading': 'Apply for leave', 'save_label': 'Submit request',
            'form_description': 'Choose a leave type and enter the dates of your request.',
            'can_choose_employee': self.request.user.has_perm(REVIEW_LEAVE_PERMISSION),
        })
        return context


class LeaveRequestDetailPageView(HRMPageView):
    template_name = 'hrm/leave_request_detail.html'
    resource_key = 'leave-request'
    mode = 'detail'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        queryset = LeaveRequest.objects.select_related('employee', 'leave_type', 'reviewed_by')
        leave = get_object_or_404(leave_requests_for_user(queryset, user), pk=self.kwargs['pk'])
        context.update({'page_label': 'Leave request details', 'leave': leave, 'approved_days': leave.approved_days.all()})
        if leave.status == LeaveRequest.Status.PENDING and user.has_perm(REVIEW_LEAVE_PERMISSION) and leave.employee.user_id != user.pk:
            context['review_api_url'] = reverse('hrm:leave-request-review', args=[leave.pk])
        return context


# ==============================================================================
# Promotions & Designation History (merged from promotion_pages.py)
# ==============================================================================

class PromotionPageView(ProtectedAccountPageView):
    permission_required = (VIEW_PROMOTIONS,)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='hrm', section_label='HRM', hrm_group='employee', hrm_key='promotions',
            resource={'singular': 'designation change', 'plural': 'designation changes'},
            list_url=reverse('hrm_pages:promotion-list'), **kwargs,
        )


class PromotionListPageView(PromotionPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        api_url = reverse('hrm:promotion-list')
        employee = self.request.GET.get('employee_id')
        if employee:
            api_url += '?' + urlencode({'employee_id': employee})
        return super().get_context_data(
            page_label='Promotions and designation history', list_heading='Promotions and designation history',
            list_api_url=api_url, hide_list_hint=True,
            list_description='Review recorded and scheduled designation changes.',
            can_add=self.request.user.has_perms(RECORD_PROMOTIONS),
            add_url=reverse('hrm_pages:add-promotion'), add_label='Record change',
            view_url_template=reverse('hrm_pages:promotion-detail', args=[0]),
            columns=[{'key': key, 'label': label, 'type': kind} for key, label, kind in (
                ('employee_name', 'Employee', 'text'), ('employee_code', 'Code', 'text'),
                ('previous_designation_name', 'Previous designation', 'text'), ('designation_name', 'Designation', 'text'),
                ('effective_date', 'Effective date', 'text'), ('status', 'Status', 'text'), ('actions', 'Actions', 'edit'),
            )], **kwargs,
        )


class PromotionDetailPageView(PromotionPageView):
    template_name = 'hrm/promotion_detail.html'

    def get_context_data(self, **kwargs):
        entry = get_object_or_404(history_queryset(), pk=self.kwargs['pk'])
        can_correct = (entry.kind != HISTORY.OPENING and not entry.is_superseded
                       and self.request.user.has_perms(CORRECT_PROMOTIONS))
        return super().get_context_data(
            page_label='Designation change', entry=DesignationHistorySerializer(entry).data,
            correction_url=reverse('hrm_pages:correct-promotion', args=[entry.pk]) if can_correct else '', **kwargs,
        )


class PromotionAddPageView(PromotionPageView):
    template_name = 'inventory/add.html'
    permission_required = RECORD_PROMOTIONS

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_label='Record designation change', page_mode='add', form_heading='Record designation change',
            form_description='Select the employee, new designation and date it takes effect.',
            save_label='Record change', today=business_date().isoformat(),
            create_api_url=reverse('hrm:promotion-list'), options_api_url=reverse('hrm:promotion-options'),
            fields_template='hrm/fields/promotion.html', hide_catalog_hint=True, **kwargs,
        )


class PromotionCorrectionPageView(PromotionPageView):
    template_name = 'inventory/add.html'
    permission_required = CORRECT_PROMOTIONS

    def get_context_data(self, **kwargs):
        entry = get_object_or_404(history_queryset(), pk=self.kwargs['pk'])
        if entry.kind == HISTORY.OPENING or entry.is_superseded:
            raise Http404('Choose the latest revision of a designation change.')
        return super().get_context_data(
            page_label='Correct designation change', form_heading='Correct designation change',
            form_description=f'{entry.employee_name} ({entry.employee_code}) · {entry.effective_date}',
            save_label='Record correction', correcting=True,
            create_api_url=reverse('hrm:promotion-correction', args=[entry.pk]),
            options_api_url=reverse('hrm:promotion-correction-options'),
            fields_template='hrm/fields/promotion.html', hide_catalog_hint=True, **kwargs,
        )
