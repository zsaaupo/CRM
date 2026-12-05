from django import forms
from django.db.models import Q
from django.utils import timezone

from account.permissions import has_role_permissions
from accounting.models import FinancialAccount
from purchase.models import PurchaseOrder
from warehouse.scope import scoped_queryset

from .models import (
    ZERO, InputTaxCredit, SupplierInvoice, TaxAdjustment, TaxDeposit, TaxDocument, TaxFilingAmendment, TaxPeriod,
    TaxRegistration, TaxRule, TaxWarehouse, WithholdingCertificate,
)
from .permissions import POST_DEPOSIT, registration_scope


class TaxFormMixin:
    def __init__(self, *args, scope, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        registrations = registration_scope(scope)
        for name, field in self.fields.items():
            if isinstance(field, forms.DateField):
                field.widget = forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'})
            if name == 'registration':
                field.queryset = registrations
            elif name == 'period':
                field.queryset = field.queryset.filter(registration__in=registrations)
            elif name == 'warehouse':
                field.queryset = scoped_queryset(field.queryset, scope, 'pk')
            elif name == 'document':
                field.queryset = scoped_queryset(field.queryset, scope)
            if not isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'form-input'
            if isinstance(field.widget, forms.Textarea):
                field.widget.attrs['rows'] = 3


class RegistrationForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = TaxRegistration
        fields = ('name', 'bin_number', 'tin_number', 'address', 'enabled_from')


class WarehouseForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = TaxWarehouse
        fields = ('registration', 'warehouse')


class RuleForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = TaxRule
        fields = ('registration', 'direction', 'product', 'classification', 'classification_code', 'rate',
                  'inclusive', 'legal_reference', 'effective_from', 'effective_to')


class PeriodForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = TaxPeriod
        fields = ('registration', 'starts_on', 'ends_on', 'due_on', 'return_form', 'opening_credit')


class AdjustmentForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = TaxAdjustment
        fields = ('period', 'direction', 'amount', 'reference', 'reason')


class DepositForm(TaxFormMixin, forms.ModelForm):
    account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), required=False,
                                    label='Post to financial account',
                                    help_text='Select an account to record this outflow in the CRM ledger.')

    class Meta:
        model = TaxDeposit
        fields = ('period', 'kind', 'paid_on', 'amount', 'reference', 'account')

    def __init__(self, *args, scope, actor=None, **kwargs):
        super().__init__(*args, scope=scope, **kwargs)
        if actor and has_role_permissions(actor, POST_DEPOSIT):
            self.fields['account'].queryset = scoped_queryset(FinancialAccount.objects.filter(is_active=True), scope)
        elif self.is_bound:
            self.fields['account'].widget = forms.HiddenInput()
        else:
            del self.fields['account']


class SupplierInvoiceForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = SupplierInvoice
        fields = ('number', 'invoice_date', 'record_on', 'tax_amount', 'total', 'evidence_reference', 'vds', 'tds',
                  'withholding_reference')
        labels = {'tax_amount': 'VAT on supplier invoice', 'vds': 'VDS in base currency', 'tds': 'TDS in base currency'}

    def __init__(self, *args, settle_completed=False, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ('vds', 'tds', 'withholding_reference'):
            self.fields[name].required = False
            self.fields[name].disabled = settle_completed

    def clean(self):
        values = super().clean()
        for name in ('vds', 'tds'):
            if values.get(name) is None:
                values[name] = ZERO
        return values

    def clean_invoice_date(self):
        date = self.cleaned_data['invoice_date']
        if date > timezone.localdate():
            raise forms.ValidationError('Use an invoice date on or before today.')
        return date


class SupplierPurchaseForm(TaxFormMixin, forms.Form):
    purchase = forms.ModelChoiceField(queryset=PurchaseOrder.objects.none())

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, scope=scope, **kwargs)
        self.fields['purchase'].queryset = scoped_queryset(invoice_purchases(), scope)


def invoice_purchases():
    draft = Q(is_received=False, warehouse__taxwarehouse__registration__is_enabled=True,
              warehouse__taxwarehouse__registration__enabled_from__lte=timezone.localdate())
    awaiting_invoice = Q(is_received=True, tax_receipt__isnull=False, taxdocument__isnull=True)
    return PurchaseOrder.objects.filter(draft | awaiting_invoice, supplier__isnull=False).select_related('supplier', 'warehouse')


class InputCreditForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = InputTaxCredit
        fields = ('period', 'eligible', 'claimed', 'evidence_reference')

    def __init__(self, *args, document, **kwargs):
        super().__init__(*args, **kwargs)
        periods = self.fields['period']
        periods.queryset = periods.queryset.filter(registration=document.registration, closed_at__isnull=True)


class FilingForm(TaxFormMixin, forms.Form):
    filed_on = forms.DateField()
    filing_reference = forms.CharField(max_length=120)


class WithholdingCertificateForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = WithholdingCertificate
        fields = ('document', 'kind', 'number', 'issued_on', 'evidence_reference')

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, actor=actor, **kwargs)
        records = self.fields['document'].queryset
        self.fields['document'].queryset = records.filter(kind=TaxDocument.Kind.PURCHASE) if (
            actor and has_role_permissions(actor, ('tax_management.view_taxdocument',))
        ) else records.none()


class FilingAmendmentForm(TaxFormMixin, forms.ModelForm):
    class Meta:
        model = TaxFilingAmendment
        fields = ('period', 'filed_on', 'filing_reference', 'net_vat_payable', 'reason')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['period'].queryset = self.fields['period'].queryset.exclude(filing_reference='')
