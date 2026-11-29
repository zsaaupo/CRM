from django.urls import reverse

from account.permissions import has_role_permissions
from accounting.services import STATEMENT_VIEW
from hrm.permissions import PAYROLL_DETAIL
from warehouse.activity import available_reports
from warehouse.scope import has_warehouse_scope
from .analytics_access import ReportAccess
from .analytics_catalog import ANALYTICS_REPORTS, SECTIONS
from .catalog import REPORTS


PAGES = {
    ('purchase_pages', 'purchase-list'): ('purchase', 'list'),
    ('purchase_pages', 'purchase-detail'): ('purchase', 'detail'),
    ('sale_pages', 'sale-list'): ('sale', 'list'),
    ('sale_pages', 'sale-detail'): ('sale', 'detail'),
    ('sale_pages', 'packing-slip-list'): ('packing-slip', 'list'),
    ('warehouse_pages', 'transfer-list'): ('transfer', 'list'),
    ('warehouse_pages', 'transfer-detail'): ('transfer', 'detail'),
}


def report_actions(request):
    match = request.resolver_match
    page = PAGES.get((match.namespace, match.url_name)) if match else None
    if not page or not has_role_permissions(request.user, REPORTS[page[0]].permissions) or not has_warehouse_scope(request.user):
        return {'report_links': {}}
    kind, mode = page
    key = 'list_url_template' if mode == 'list' else 'detail_url'
    return {'report_links': {key: reverse(f'report:{kind}-pdf', args=[0 if mode == 'list' else match.kwargs['pk']])}}


def report_groups(request):
    if hasattr(request, 'report_groups'):
        return request.report_groups
    if not hasattr(request, 'report_access'):
        request.report_access = ReportAccess(request.user)
    access = request.report_access
    groups = {section: [] for section in SECTIONS}
    for key, spec in ANALYTICS_REPORTS.items():
        if access.can_open(spec):
            groups[spec.section].append({'key': key, 'title': spec.title, 'url': reverse(f'report_pages:{key}')})

    if access.has(STATEMENT_VIEW):
        groups['Accounting'] = [
            {'title': label, 'url': reverse(f'accounting_pages:{name}')}
            for label, name in [('Cash flow', 'cash-flow-list'), ('Ledger', 'ledger'),
                                ('Daybook', 'daybook'), ('Balance Sheet', 'balance-sheet')]
        ]
    if access.scoped and available_reports(access.scope):
        groups['Products & Stock'].append({'title': 'Warehouse Activity', 'url': reverse('warehouse_pages:report')})
    if access.has(('warehouse.view_stock',)):
        groups['Products & Stock'].append({'title': 'Stock Chart', 'url': reverse('warehouse_pages:stock-chart')})
    if request.user.has_perms(PAYROLL_DETAIL):
        groups['HR & Payroll'] = [{'title': 'Payroll Report', 'url': reverse('hrm_pages:payroll-report')}]
    request.report_groups = [{'title': section, 'links': links} for section, links in groups.items() if links]
    return request.report_groups


def report_navigation(request):
    return {'reports_menu': report_groups(request) if request.user.is_authenticated else []}
