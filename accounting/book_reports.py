from django import forms
from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from common.error_response import error_response

from warehouse.scope import all_warehouse_access, warehouse_scope
from .models import FinancialAccount
from .page_views import FinancePageView
from .services import STATEMENT_VIEW
from .services.reports import SOURCES, daybook


class DaybookFilters(forms.Form):
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), required=False, empty_label='All accounts')
    source = forms.ChoiceField(required=False, choices=[('', 'All sources'), *((k, v[0]) for k, v in SOURCES.items())])
    q = forms.CharField(label='Search voucher, account or reference', required=False, max_length=160)
    status = forms.ChoiceField(required=False, choices=[('posted', 'Posted')])
    order = forms.ChoiceField(required=False, choices=[('oldest', 'Oldest first'), ('newest', 'Newest first')])

    def clean(self):
        data = super().clean()
        if data.get('start_date') and data.get('end_date') and data['start_date'] > data['end_date']:
            self.add_error('end_date', 'Choose an end date on or after the start date.')
        return data


@method_decorator(never_cache, name='dispatch')
class DaybookView(FinancePageView):
    permission_required = STATEMENT_VIEW
    template_name = 'accounting/daybook.html'
    finance_key = 'daybook'
    json_response = False

    def handle_no_permission(self):
        if self.json_response:
            if not self.request.user.is_authenticated:
                return error_response(403, code='not_authenticated', message='Sign in to continue.')
            return error_response(403, message='Statement permission and warehouse access are required.')
        return super().handle_no_permission()

    @transaction.atomic
    def get(self, request, *args, **kwargs):
        accounts = self.accounts().filter(currency=settings.INVENTORY_BASE_CURRENCY)
        today = timezone.localdate()
        params = request.GET.copy()
        if not any(k in params for k in ('start_date', 'end_date')):
            params.update({'start_date': today.isoformat(), 'end_date': today.isoformat()})
        form = DaybookFilters(params)
        form.fields['account'].queryset = accounts
        for field in form.fields.values():
            field.widget.attrs['class'] = 'form-input'
        printing = request.GET.get('print') == '1'
        report = None
        if form.is_valid():
            report = daybook(accounts, form.cleaned_data, params.get('page'), printing)
        scope = warehouse_scope(request.user)
        metadata = dict(currency=settings.INVENTORY_BASE_CURRENCY, generated_at=timezone.now(),
                        scope_label='All warehouses and shared accounts' if all_warehouse_access(scope) else str(scope.warehouse))
        if self.json_response:
            if report is None:
                return error_response(400, errors=form.errors)
            return JsonResponse({**metadata, **report})
        context = self.get_context_data(**kwargs)
        params.pop('page', None)
        params.pop('print', None)
        context.update(**metadata, form=form, report=report, printing=printing,
                       query=params.urlencode(), page_label='Daybook')
        return self.render_to_response(context)
