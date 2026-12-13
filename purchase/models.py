from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from common.calculations import MONEY_PRECISION
from common.document_numbers import generate_document_number
from common.models import TimeStampedModel, TradeStatus, VATPricedLine, VATPricedOrder


def generate_order_number():
    return generate_document_number('PO')


def generate_return_number():
    return generate_document_number('PR')


class PurchaseOrder(VATPricedOrder, TimeStampedModel):
    order_number = models.CharField(max_length=50, unique=True, default=generate_order_number, editable=False)
    supplier = models.ForeignKey('people.Party', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='purchase_orders')
    order_date = models.DateField(default=timezone.localdate)
    expected_date = models.DateField(null=True, blank=True)
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT, null=True, blank=True,
                                  related_name='purchase_orders')
    payment_account = models.ForeignKey('accounting.FinancialAccount', on_delete=models.PROTECT, null=True,
                                        blank=True, related_name='purchases_to_pay')
    is_received = models.BooleanField(default=False, editable=False)
    currency = models.ForeignKey('inventory.Currency', to_field='code', on_delete=models.PROTECT,
                                 related_name='purchase_orders')
    exchange_rate = models.DecimalField(max_digits=20, decimal_places=8,
                                        validators=[MinValueValidator(Decimal('0.00000001'))],
                                        help_text='Snapshot: base-currency units per one order-currency unit.')
    status = models.ForeignKey(TradeStatus, to_field='code', on_delete=models.PROTECT,
                               default='draft', related_name='purchase_orders')
    supplier_reference = models.CharField(max_length=100, blank=True)
    shipping_cost = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0'),
                                        validators=[MinValueValidator(0)])
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-order_date', '-pk']
        constraints = [
            models.CheckConstraint(condition=Q(exchange_rate__gt=0), name='purchase_order_rate_positive'),
            models.CheckConstraint(condition=Q(shipping_cost__gte=0), name='purchase_order_shipping_nonneg'),
            models.CheckConstraint(condition=Q(expected_date__isnull=True) | Q(expected_date__gte=F('order_date')),
                                   name='purchase_order_dates_valid'),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_purchase_order
        validate_purchase_order(self)

    @property
    def subtotal(self):
        return self.calculate_totals()[0]

    @property
    def tax_total(self):
        return self.calculate_totals()[1]

    @property
    def grand_total(self):
        return self.calculate_totals()[2]

    @property
    def original_payment_amount(self):
        if hasattr(self, 'posted_payment_amount'):
            return self.posted_payment_amount
        return self.payments.filter(purchase_return__isnull=True).values_list('amount', flat=True).first()

    def calculate_totals(self):
        from .services.services import calculate_purchase_order_totals
        return calculate_purchase_order_totals(self)

    def __str__(self):
        return self.order_number


class PurchaseOrderItem(VATPricedLine, TimeStampedModel):
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name='items')
    line_number = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    product = models.ForeignKey('inventory.Product', on_delete=models.PROTECT, related_name='purchase_order_items')
    description = models.TextField(blank=True, help_text='Description snapshot for this order line.')
    unit = models.ForeignKey('inventory.UnitOfMeasure', on_delete=models.PROTECT, related_name='purchase_order_items')
    quantity = models.DecimalField(max_digits=14, decimal_places=2,
                                   validators=[MinValueValidator(Decimal('0.01'))])
    unit_price = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(0)])
    discount_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0'),
                                          validators=[MinValueValidator(0)], help_text='Discount for the entire line.')
    rounding_adjustment = models.DecimalField(
        max_digits=16, decimal_places=2, default=Decimal('0.00'), editable=False,
        help_text='Preserves the posted amount when a received line is converted to two decimal places.',
    )
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'),
                                   validators=[MinValueValidator(0), MaxValueValidator(100)])

    class Meta:
        ordering = ['line_number', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['purchase_order', 'line_number'], name='purchase_order_line_unique'),
            models.CheckConstraint(condition=Q(line_number__gt=0), name='purchase_item_line_positive'),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='purchase_item_quantity_positive'),
            models.CheckConstraint(condition=Q(unit_price__gte=0, discount_amount__gte=0), name='purchase_item_prices_nonneg'),
            models.CheckConstraint(condition=Q(discount_amount__lte=F('quantity') * F('unit_price')),
                                   name='purchase_item_discount_bounds'),
            models.CheckConstraint(condition=Q(tax_rate__gte=0, tax_rate__lte=100), name='purchase_item_tax_bounds'),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_purchase_order_item
        validate_purchase_order_item(self)

    @property
    def net_amount(self):
        return self.calculate_amounts()[0]

    @property
    def tax_amount(self):
        return self.calculate_amounts()[1]

    @property
    def line_total(self):
        return self.calculate_amounts()[2]

    def calculate_amounts(self):
        from .services.services import calculate_purchase_order_item_amounts
        return calculate_purchase_order_item_amounts(self)

    def __str__(self):
        return f'{self.purchase_order.order_number} / {self.line_number}'


class PurchaseReturn(TimeStampedModel):
    return_number = models.CharField(max_length=50, unique=True, default=generate_return_number, editable=False)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name='returns')
    return_date = models.DateField(default=timezone.localdate)
    notes = models.TextField(blank=True)
    is_completed = models.BooleanField(default=False, editable=False)
    completed_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ['-return_date', '-pk']
        constraints = [models.CheckConstraint(
            condition=Q(is_completed=False, completed_at__isnull=True) | Q(is_completed=True, completed_at__isnull=False),
            name='purchase_return_completion_valid',
        )]

    def clean(self):
        super().clean()
        from .services.services import validate_purchase_return
        validate_purchase_return(self)

    def __str__(self):
        return self.return_number


class PurchaseReturnItem(TimeStampedModel):
    purchase_return = models.ForeignKey(PurchaseReturn, on_delete=models.PROTECT, related_name='items')
    purchase_order_item = models.ForeignKey(PurchaseOrderItem, on_delete=models.PROTECT, related_name='return_items')
    quantity = models.DecimalField(max_digits=14, decimal_places=2,
                                   validators=[MinValueValidator(Decimal('0.01'))])

    class Meta:
        ordering = ['purchase_order_item__line_number', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['purchase_return', 'purchase_order_item'], name='purchase_return_order_item_unique'),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='purchase_return_item_quantity_positive'),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_purchase_return_item
        validate_purchase_return_item(self)
