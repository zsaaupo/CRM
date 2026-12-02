from dataclasses import asdict

from django.core.paginator import Paginator
from django.http import JsonResponse
from django.urls import reverse

from account.page_views import ProtectedAccountPageView
from common.error_response import error_response
from common.views import BasePagination

from .analytics import ReportData
from .analytics_access import ReportAccess
from .analytics_catalog import ANALYTICS_REPORTS
from .analytics_forms import report_filters
from .context_processors import report_groups


SETUP = {
    'customer-group': (('customergroup', 'Customer groups'), ('customergroupmembership', 'Group memberships')),
    'product-expiry': (('productexpirylot', 'Expiry lots'),),
    'product-quantity-alert': (('stockthreshold', 'Stock thresholds'),),
    'daily-sale-objective': (('dailysalesobjective', 'Daily sales targets'),),
}


class ReportIndexPage(ProtectedAccountPageView):
    template_name = 'report/index.html'
    extra_context = {'page_section': 'reports', 'page_label': 'Reports', 'report_key': 'index'}

    def has_permission(self):
        return bool(report_groups(self.request))


class AnalyticsReportPage(ProtectedAccountPageView):
    template_name = 'report/analytics.html'
    report_key = ''
    json_response = False

    @property
    def spec(self):
        return ANALYTICS_REPORTS[self.report_key]

    def has_permission(self):
        if not hasattr(self.request, 'report_access'):
            self.request.report_access = ReportAccess(self.request.user)
        return self.request.report_access.can_open(self.spec)

    def handle_no_permission(self):
        if self.json_response:
            if not self.request.user.is_authenticated:
                return error_response(403, code='not_authenticated', message='Sign in to continue.')
            return error_response(403)
        return super().handle_no_permission()

    def get(self, request, **kwargs):
        access = request.report_access
        form = report_filters(request, self.spec, access)
        report = ReportData(access, form.cleaned_data, self.spec).data() if form.is_valid() else None
        page = Paginator(report.rows, BasePagination.page_size).get_page(request.GET.get('page')) if report else None
        if self.json_response:
            if report is None:
                return error_response(400, errors=form.errors)
            report.rows = page.object_list
            return JsonResponse({
                **asdict(report), 'title': self.spec.title, 'chart_type': self.spec.chart,
                'page': page.number, 'pages': page.paginator.num_pages, 'count': page.paginator.count,
            })
        setup = []
        if request.user.is_staff:
            for model, label in SETUP.get(self.report_key, ()):
                if request.user.has_perm(f'report.view_{model}') or request.user.has_perm(f'report.change_{model}'):
                    setup.append((label, reverse(f'admin:report_{model}_changelist')))
        return self.render_to_response(self.get_context_data(
            page_section='reports', page_label=self.spec.title, report_key=self.report_key, section=self.spec.section,
            form=form, report=report, page=page, chart_type=self.spec.chart, setup=setup,
            has_links=report is not None and any(row.url for row in page.object_list),
        ))
