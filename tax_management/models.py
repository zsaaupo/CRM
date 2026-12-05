from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q

from common.models import TimeStampedModel


ZERO = Decimal('0')
MONEY = Decimal('.0001')
NONNEGATIVE = [MinValueValidator(ZERO)]


class TaxRegistration(TimeStampedModel):
    name = models.CharField('legal name', max_length=180)
    bin_number = models.CharField('BIN', max_length=40, unique=True)
    tin_number = models.CharField('TIN', max_length=40, blank=True)
    address = models.TextField()
    enabled_from = models.DateField(help_text='First date this registration handles transactions in the CRM.')
    is_enabled = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ('name', 'pk')
        permissions = [('activate_taxregistration', 'Can activate VAT registration')]

    def __str__(self):
        return f'{self.name} ({self.bin_number})'


class TaxWarehouse(TimeStampedModel):
    warehouse = models.OneToOneField('warehouse.WareHouse', on_delete=models.PROTECT)
    registration = models.ForeignKey(TaxRegistration, on_delete=models.PROTECT, related_name='locations')

    def __str__(self):
        return str(self.warehouse)


class TaxDirection(models.TextChoices):
    SALE = 'sale', 'Sales'
    PURCHASE = 'purchase', 'Purchases'


class TaxClassification(models.TextChoices):
    STANDARD = 'standard', 'Standard rated'
    REDUCED = 'reduced', 'Reduced rated'
    ZERO_RATED = 'zero_rated', 'Zero rated'
    EXEMPT = 'exempt', 'Exempt'
    OUTSIDE_SCOPE = 'outside_scope', 'Outside scope'


class TaxRule(TimeStampedModel):
    registration = models.ForeignKey(TaxRegistration, on_delete=models.PROTECT, related_name='rules')
    direction = models.CharField(max_length=10, choices=TaxDirection.choices)
    product = models.ForeignKey('inventory.Product', on_delete=models.PROTECT, null=True, blank=True,
                                help_text='Leave blank for the shipping charge.')
    classification = models.CharField(max_length=16, choices=TaxClassification.choices)
    classification_code = models.CharField('HS or service code', max_length=40, blank=True)
    rate = models.DecimalField(max_digits=7, decimal_places=4, validators=[*NONNEGATIVE, MaxValueValidator(100)])
    inclusive = models.BooleanField('price includes VAT', default=False)
    legal_reference = models.CharField(max_length=200)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ('-effective_from', '-pk')
        indexes = [models.Index(fields=('registration', 'direction', 'product', 'effective_from'))]
        constraints = [
            models.CheckConstraint(condition=Q(effective_to__isnull=True) | Q(effective_to__gte=F('effective_from')),
                                   name='tax_rule_dates_valid'),
            models.CheckConstraint(condition=Q(rate__lte=100) & (
                Q(classification__in=[TaxClassification.STANDARD, TaxClassification.REDUCED], rate__gt=0)
                | Q(classification__in=[TaxClassification.ZERO_RATED, TaxClassification.EXEMPT,
                                        TaxClassification.OUTSIDE_SCOPE], rate=0)), name='tax_rule_rate_valid'),
        ]

    def __str__(self):
        return f'{self.get_direction_display()} · {self.product or "Shipping"} · {self.effective_from}'


class TaxPeriod(TimeStampedModel):
    class ReturnForm(models.TextChoices):
        VAT = '9.1', 'Mushak 9.1'
        TRADER = '9.1.1', 'Mushak 9.1.1'

    registration = models.ForeignKey(TaxRegistration, on_delete=models.PROTECT, related_name='periods')
    starts_on = models.DateField()
    ends_on = models.DateField()
    due_on = models.DateField()
    return_form = models.CharField(max_length=5, choices=ReturnForm.choices)
    opening_credit = models.DecimalField(max_digits=18, decimal_places=4, default=ZERO, validators=NONNEGATIVE)
    closed_at = models.DateTimeField(null=True, blank=True, editable=False)
    closing_totals = models.JSONField(default=dict, editable=False)
    filing_reference = models.CharField(max_length=120, blank=True, editable=False)
    filed_on = models.DateField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ('-starts_on', '-pk')
        constraints = [
            models.CheckConstraint(condition=Q(ends_on__gte=F('starts_on'), due_on__gte=F('ends_on')),
                                   name='tax_period_dates_valid'),
            models.CheckConstraint(condition=Q(opening_credit__gte=0), name='tax_period_credit_nonnegative'),
        ]
        permissions = [('close_taxperiod', 'Can close tax period'), ('file_taxperiod', 'Can record VAT filing')]

    def __str__(self):
        return f'{self.starts_on} – {self.ends_on}'


class TaxSequence(models.Model):
    registration = models.ForeignKey(TaxRegistration, on_delete=models.PROTECT)
    fiscal_year = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=16)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('registration', 'fiscal_year', 'kind'),
                                               name='tax_sequence_unique')]


class TaxDocument(TimeStampedModel):
    class Kind(models.TextChoices):
        SALE = 'sale', 'Output VAT invoice'
        PURCHASE = 'purchase', 'Supplier VAT invoice'
        SALE_RETURN = 'sale_return', 'Sales credit note'
        PURCHASE_RETURN = 'purchase_return', 'Purchase VAT adjustment'

    registration = models.ForeignKey(TaxRegistration, on_delete=models.PROTECT)
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT)
    period = models.ForeignKey(TaxPeriod, on_delete=models.PROTECT, related_name='documents')
    kind = models.CharField(max_length=16, choices=Kind.choices)
    number = models.CharField(max_length=64)
    tax_date = models.DateField()
    source_number = models.CharField(max_length=50)
    sale = models.OneToOneField('sale.SalesOrder', on_delete=models.PROTECT, null=True, blank=True)
    chalan = models.OneToOneField('sale.Chalan', on_delete=models.PROTECT, null=True, blank=True)
    purchase = models.OneToOneField('purchase.PurchaseOrder', on_delete=models.PROTECT, null=True, blank=True)
    sale_return = models.OneToOneField('sale.SalesReturn', on_delete=models.PROTECT, null=True, blank=True)
    purchase_return = models.OneToOneField('purchase.PurchaseReturn', on_delete=models.PROTECT, null=True, blank=True)
    original = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='adjustments')
    party = models.ForeignKey('people.Party', on_delete=models.PROTECT, null=True, blank=True)
    supplier_invoice = models.CharField(max_length=100, blank=True)
    currency = models.CharField(max_length=12)
    exchange_rate = models.DecimalField(max_digits=20, decimal_places=8)
    net_amount = models.DecimalField(max_digits=22, decimal_places=4)
    tax_amount = models.DecimalField(max_digits=22, decimal_places=4)
    total = models.DecimalField(max_digits=22, decimal_places=4)
    base_tax = models.DecimalField(max_digits=22, decimal_places=4)
    snapshot = models.JSONField()

    class Meta:
        ordering = ('-tax_date', '-pk')
        constraints = [
            models.UniqueConstraint(fields=('registration', 'number'), name='tax_document_number_unique'),
            models.UniqueConstraint(fields=('registration', 'party', 'supplier_invoice'),
                                    condition=~Q(supplier_invoice=''), name='tax_supplier_invoice_unique'),
        ]

    def __str__(self):
        return self.number


class SupplierInvoice(TimeStampedModel):
    purchase = models.OneToOneField('purchase.PurchaseOrder', on_delete=models.PROTECT, related_name='supplier_tax_invoice')
    supplier = models.ForeignKey('people.Party', on_delete=models.PROTECT, editable=False)
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT, editable=False)
    number = models.CharField(max_length=100)
    invoice_date = models.DateField()
    record_on = models.DateField(null=True, blank=True, help_text='Use the invoice date by default. Enter an approved later date to record a late invoice in an open period.')
    tax_amount = models.DecimalField(max_digits=18, decimal_places=4, validators=NONNEGATIVE)
    total = models.DecimalField(max_digits=18, decimal_places=4, validators=NONNEGATIVE)
    evidence_reference = models.CharField(max_length=200)
    vds = models.DecimalField(max_digits=15, decimal_places=4, default=ZERO, validators=NONNEGATIVE)
    tds = models.DecimalField(max_digits=15, decimal_places=4, default=ZERO, validators=NONNEGATIVE)
    withholding_reference = models.CharField(max_length=200, blank=True)

    class Meta:
        permissions = [('authorize_supplier_withholding', 'Can authorize supplier VDS and TDS')]


class PurchaseTaxReceipt(TimeStampedModel):
    purchase = models.OneToOneField('purchase.PurchaseOrder', on_delete=models.PROTECT, related_name='tax_receipt')
    registration = models.ForeignKey(TaxRegistration, on_delete=models.PROTECT)
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT)
    received_on = models.DateField()
    snapshot = models.JSONField()


class InputTaxCredit(TimeStampedModel):
    document = models.OneToOneField(TaxDocument, on_delete=models.PROTECT, related_name='credit')
    period = models.ForeignKey(TaxPeriod, on_delete=models.PROTECT, related_name='credits')
    eligible = models.DecimalField(max_digits=22, decimal_places=4, validators=NONNEGATIVE)
    claimed = models.DecimalField(max_digits=22, decimal_places=4, validators=NONNEGATIVE)
    evidence_reference = models.CharField(max_length=200)
    creditable_base = models.DecimalField(max_digits=22, decimal_places=4, editable=False)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(claimed__gte=0, eligible__gte=F('claimed')),
                                              name='tax_credit_amounts_valid')]


class TaxDeposit(TimeStampedModel):
    class Kind(models.TextChoices):
        VAT = 'vat', 'VAT'
        VDS = 'vds', 'VAT deducted at source'
        TDS = 'tds', 'Income tax deducted at source'

    period = models.ForeignKey(TaxPeriod, on_delete=models.PROTECT, related_name='deposits')
    kind = models.CharField(max_length=3, choices=Kind.choices)
    paid_on = models.DateField()
    reference = models.CharField(max_length=120)
    amount = models.DecimalField(max_digits=18, decimal_places=4, validators=[MinValueValidator(MONEY)])

    class Meta:
        constraints = [models.UniqueConstraint(fields=('period', 'kind', 'reference'), name='tax_deposit_reference_unique')]
        permissions = [('post_taxdeposit', 'Can post deposits to the accounting ledger')]

    @property
    def type_label(self):
        return f'{self.kind.upper()} deposit'


class TaxAdjustment(TimeStampedModel):
    class Direction(models.TextChoices):
        INCREASE = 'increase', 'Increase VAT payable'
        DECREASE = 'decrease', 'Decrease VAT payable'

    period = models.ForeignKey(TaxPeriod, on_delete=models.PROTECT, related_name='adjustments')
    direction = models.CharField(max_length=8, choices=Direction.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=4, validators=[MinValueValidator(MONEY)])
    reference = models.CharField(max_length=120)
    reason = models.TextField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=('period', 'reference'), name='tax_adjustment_reference_unique')]


class WithholdingCertificate(TimeStampedModel):
    class Kind(models.TextChoices):
        VDS = 'vds', 'VDS · Mushak 6.6'
        TDS = 'tds', 'Income tax withholding'

    document = models.ForeignKey(TaxDocument, on_delete=models.PROTECT, related_name='certificates')
    kind = models.CharField(max_length=3, choices=Kind.choices)
    number = models.CharField(max_length=120)
    issued_on = models.DateField()
    evidence_reference = models.CharField(max_length=160, help_text='Filing, deposit, or certificate evidence reference.')

    class Meta:
        constraints = [models.UniqueConstraint(fields=('document', 'kind'), name='tax_certificate_document_kind_unique')]


class TaxFilingAmendment(TimeStampedModel):
    period = models.ForeignKey(TaxPeriod, on_delete=models.PROTECT, related_name='filing_amendments')
    filed_on = models.DateField()
    filing_reference = models.CharField(max_length=120)
    net_vat_payable = models.DecimalField(max_digits=18, decimal_places=4, validators=NONNEGATIVE)
    reason = models.TextField()

    class Meta:
        ordering = ('filed_on', 'pk')
        constraints = [models.UniqueConstraint(fields=('period', 'filing_reference'), name='tax_filing_amendment_unique')]
