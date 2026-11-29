from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.functions import Lower

from common.models import TimeStampedModel


class CustomerGroup(TimeStampedModel):
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [models.UniqueConstraint(Lower('name'), name='report_customer_group_name_unique')]

    def __str__(self):
        return self.name


class CustomerGroupMembership(TimeStampedModel):
    customer = models.OneToOneField('people.Party', on_delete=models.CASCADE, limit_choices_to={'is_customer': True},
                                    related_name='report_group_membership')
    group = models.ForeignKey(CustomerGroup, on_delete=models.PROTECT, related_name='memberships')

    def __str__(self):
        return f'{self.customer} · {self.group}'


class ProductExpiryLot(TimeStampedModel):
    stock = models.ForeignKey('warehouse.Stock', on_delete=models.PROTECT, related_name='expiry_lots')
    lot_number = models.CharField(max_length=80)
    expiry_date = models.DateField(db_index=True)
    quantity = models.DecimalField(max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0'))])

    class Meta:
        ordering = ['expiry_date', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['stock', 'lot_number'], name='report_stock_lot_unique'),
            models.CheckConstraint(condition=models.Q(quantity__gte=0), name='report_lot_quantity_nonnegative'),
        ]

    def __str__(self):
        return self.lot_number


class StockThreshold(TimeStampedModel):
    stock = models.OneToOneField('warehouse.Stock', on_delete=models.CASCADE, related_name='report_threshold')
    quantity = models.DecimalField(max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0'))])

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(quantity__gte=0), name='report_threshold_nonnegative')]

    def __str__(self):
        return str(self.stock)


class DailySalesObjective(TimeStampedModel):
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT, related_name='daily_sales_objectives')
    date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=4, validators=[MinValueValidator(Decimal('0.0001'))],
                                 help_text='Enter the target amount in the project’s base currency.')

    class Meta:
        ordering = ['-date', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['warehouse', 'date'], name='report_warehouse_objective_date_unique'),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name='report_objective_positive'),
        ]

    def __str__(self):
        return f'{self.warehouse} · {self.date}'
