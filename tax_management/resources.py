from dataclasses import dataclass

from django.http import Http404

from warehouse.scope import scoped_queryset

from .forms import (
    AdjustmentForm, DepositForm, FilingAmendmentForm, PeriodForm, RegistrationForm, RuleForm, WarehouseForm,
    WithholdingCertificateForm,
)
from .models import TaxAdjustment, TaxDeposit, TaxFilingAmendment, TaxPeriod, TaxRegistration, TaxRule, TaxWarehouse, WithholdingCertificate
from .permissions import registration_scope


@dataclass(frozen=True)
class Resource:
    label: str
    model: type
    form: type
    columns: tuple

    def permission(self, action):
        return f'tax_management.{action}_{self.model._meta.model_name}'

    def queryset(self, scope):
        registrations = registration_scope(scope)
        if self.model is TaxRegistration:
            return registrations
        records = self.model.objects.all()
        if self.model is TaxWarehouse:
            return scoped_queryset(records.select_related('warehouse', 'registration'), scope)
        if self.model is WithholdingCertificate:
            return scoped_queryset(records.select_related('document'), scope, 'document__warehouse_id')
        if self.model in (TaxAdjustment, TaxDeposit, TaxFilingAmendment):
            return records.filter(period__registration__in=registrations).select_related('period', 'period__registration')
        records = records.filter(registration__in=registrations).select_related('registration')
        return records.select_related('product') if self.model is TaxRule else records


RESOURCES = {
    'registrations': Resource('Registrations', TaxRegistration, RegistrationForm,
                              ('name', 'bin_number', 'enabled_from', 'is_enabled')),
    'warehouses': Resource('Registered warehouses', TaxWarehouse, WarehouseForm, ('warehouse', 'registration')),
    'rules': Resource('VAT rules', TaxRule, RuleForm,
                      ('registration', 'direction', 'product', 'classification', 'rate', 'inclusive',
                       'effective_from', 'effective_to', 'legal_reference')),
    'periods': Resource('VAT periods', TaxPeriod, PeriodForm,
                        ('registration', 'starts_on', 'ends_on', 'due_on', 'return_form', 'closed_at')),
    'adjustments': Resource('VAT adjustments', TaxAdjustment, AdjustmentForm,
                            ('period', 'direction', 'amount', 'reference', 'reason')),
    'deposits': Resource('Government deposits', TaxDeposit, DepositForm,
                         ('period', 'kind', 'paid_on', 'amount', 'reference')),
    'certificates': Resource('Withholding certificates', WithholdingCertificate, WithholdingCertificateForm,
                             ('document', 'kind', 'number', 'issued_on', 'evidence_reference')),
    'amendments': Resource('Filing amendments', TaxFilingAmendment, FilingAmendmentForm,
                           ('period', 'filed_on', 'filing_reference', 'net_vat_payable', 'reason')),
}


def resource_for(key):
    try:
        return RESOURCES[key]
    except KeyError as exc:
        raise Http404('VAT resource not found.') from exc
