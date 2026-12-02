"""All-time cash and fund positions for active financial accounts."""
import csv

from django import forms
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from common.error_response import error_response

from report.rendering import ReportUnavailable, render_pdf
from warehouse.scope import warehouse_scope
from .page_views import FinancePageView
from .services import STATEMENT_VIEW
from .services.reports import AMOUNTS, balance_sheet


COLUMNS = {
    'name': 'Account', 'type': 'Type', 'opening_balance': 'Opening balance',
    'inflow': 'Money in', 'outflow': 'Money out', 'balance': 'Current balance',
}
LIMITS = ('10', '25', '50', 'all')


class BalanceSheetFilters(forms.Form):
    search = forms.CharField(required=False, max_length=150)
    sort_by = forms.ChoiceField(choices=[('id', 'ID'), *COLUMNS.items()])
    sort_dir = forms.ChoiceField(choices=[('asc', 'Ascending'), ('desc', 'Descending')])
    limit = forms.ChoiceField(choices=[(limit, limit) for limit in LIMITS])
    page = forms.IntegerField(min_value=1)
    export = forms.ChoiceField(required=False, choices=[('csv', 'CSV'), ('pdf', 'PDF')])


def table_context(report):
    return dict(columns=COLUMNS.items(),
                rows=[(row['id'], [(key, row[key]) for key in COLUMNS]) for row in report['results']],
                page_amounts=report['page_totals'].values(), filtered_amounts=report['filtered_totals'].values())


def csv_response(report):
    response = HttpResponse(content_type='text/csv; charset=utf-8',
                            headers={'Content-Disposition': 'attachment; filename="balance-sheet.csv"'})
    writer = csv.writer(response)
    writer.writerow(COLUMNS.values())
    for row in report['results']:
        values = []
        for key in COLUMNS:
            value = row[key]
            if key in AMOUNTS:
                value = format(value, '.4f')
            elif value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')):
                value = "'" + value
            values.append(value)
        writer.writerow(values)
    writer.writerow(['Page total', '', *report['page_totals'].values()])
    return response


@method_decorator(never_cache, name='dispatch')
class BalanceSheetView(FinancePageView):
    permission_required = STATEMENT_VIEW
    finance_key = 'balance-sheet'
    template_name = 'accounting/balance_sheet.html'
    json_response = False

    def handle_no_permission(self):
        if self.json_response:
            if not self.request.user.is_authenticated:
                return error_response(403, code='not_authenticated', message='Sign in to continue.')
            return error_response(403, message='Statement permission and warehouse access are required.')
        return super().handle_no_permission()

    def get(self, request, *args, **kwargs):
        params = request.GET.copy()
        for key, value in dict(sort_by='id', sort_dir='asc', limit='10', page='1').items():
            params.setdefault(key, value)
        form = BalanceSheetFilters(params)
        if not form.is_valid():
            if self.json_response:
                return error_response(400, errors=form.errors)
            return self.render_to_response(self.get_context_data(form=form, page_label='Balance Sheet'), status=400)

        filters = form.cleaned_data
        report = balance_sheet(warehouse_scope(request.user), filters)
        if filters['export'] == 'csv':
            return csv_response(report)
        if self.json_response and not filters['export']:
            return JsonResponse(report)
        table = table_context(report)
        if filters['export'] == 'pdf':
            try:
                pdf = render_pdf({**report, **table, 'company': {}}, 'accounting/balance_sheet_pdf.html')
            except ReportUnavailable as exc:
                if self.json_response:
                    return error_response(503, code=exc.default_code, message=exc.detail)
                return HttpResponse(str(exc.detail), status=503, content_type='text/plain')
            return HttpResponse(pdf, content_type='application/pdf', headers={
                'Content-Disposition': 'attachment; filename="balance-sheet.pdf"'})
        return self.render_to_response(self.get_context_data(
            page_label='Balance Sheet', report=report, table=table, filters=filters, limits=LIMITS))
