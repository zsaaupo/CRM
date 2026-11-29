from datetime import date, timedelta

from django import forms
from django.utils import timezone

from accounting.models import FinancialAccount
from inventory.models import UnitOfMeasure
from warehouse.models import WareHouse
from warehouse.scope import scoped_queryset


def report_filters(request, spec, access):
    today = timezone.localdate()
    month = today.year * 12 + today.month - 12
    start = date(month // 12, month % 12 + 1, 1) if spec.interval == 'month' else today.replace(day=1)
    defaults = {
        'start_date': start, 'end_date': today, 'as_of': today, 'expiry_through': today + timedelta(days=30),
        'interval': spec.interval, 'metric': 'value',
    }
    fields = (*spec.fields, 'warehouse') if spec.scoped else spec.fields
    data = {**{key: value for key, value in defaults.items() if key in fields}, **request.GET.dict()}
    form = ReportFilters(data, fields=fields, access=access)
    return form


class ReportFilters(forms.Form):
    start_date = forms.DateField(required=True, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    end_date = forms.DateField(required=True, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    as_of = forms.DateField(label='As of', required=True, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    expiry_through = forms.DateField(required=True, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    warehouse = forms.ModelChoiceField(queryset=WareHouse.objects.none(), required=False, empty_label='All accessible warehouses')
    account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), required=False, empty_label='All accessible accounts')
    unit = forms.ModelChoiceField(queryset=UnitOfMeasure.objects.order_by('name', 'pk'), required=False, empty_label='All units')
    q = forms.CharField(label='Search', max_length=160, required=False)
    interval = forms.ChoiceField(choices=[('day', 'Daily'), ('month', 'Monthly')])
    metric = forms.ChoiceField(label='Rank by', choices=[('value', 'Net sales value'), ('quantity', 'Net units sold')])
    threshold = forms.DecimalField(label='Quantity threshold', min_value=0, max_digits=18, decimal_places=6, required=False)

    def __init__(self, *args, fields, access, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields = {key: self.fields[key] for key in fields}
        if 'warehouse' in self.fields:
            self.fields['warehouse'].queryset = scoped_queryset(WareHouse.objects.order_by('name', 'pk'), access.scope, 'pk')
        if 'account' in self.fields:
            self.fields['account'].queryset = scoped_queryset(FinancialAccount.objects.order_by('name', 'pk'), access.scope)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-input'

    def clean(self):
        data = super().clean()
        start, end = data.get('start_date'), data.get('end_date')
        if start and end and start > end:
            self.add_error('end_date', 'Choose an end date on or after the start date.')
        elif start and end and (end - start).days > 3660:
            self.add_error('end_date', 'Choose a period of ten years or less.')
        if data.get('metric') == 'quantity' and not data.get('unit'):
            self.add_error('unit', 'Choose a unit to compare quantities.')
        if data.get('account') and data.get('warehouse') and data['account'].warehouse_id != data['warehouse'].pk:
            self.add_error('account', 'Choose an account in the selected warehouse.')
        return data
