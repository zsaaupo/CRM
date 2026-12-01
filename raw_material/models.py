import uuid
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from common.models import TimeStampedModel
from common.services.reorder_queries import is_low_stock
from inventory.models import RAW_MATERIAL_TYPE


QUANTITY_PRECISION = Decimal('0.000001')


class RawMaterial(TimeStampedModel):
    product = models.OneToOneField(
        'inventory.Product', on_delete=models.CASCADE, primary_key=True,
        related_name='raw_material', limit_choices_to={'product_type_id': RAW_MATERIAL_TYPE},
    )
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT, related_name='raw_materials')
    reorder_level = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True,
                                        validators=[MinValueValidator(Decimal('0'))])

    class Meta:
        ordering = ['product__name', 'pk']
        constraints = [models.CheckConstraint(
            condition=Q(reorder_level__isnull=True) | Q(reorder_level__gte=0),
            name='raw_material_reorder_level_nonnegative',
        )]

    def clean(self):
        super().clean()
        from .services.services import validate_raw_material
        validate_raw_material(self)

    @property
    def sku(self):
        return self.product.sku

    @property
    def quantity(self):
        if hasattr(self, 'on_hand'):
            return self.on_hand
        return (self.product.stocks.filter(warehouse_id=self.warehouse_id)
                .values_list('quantity', flat=True).first() or Decimal('0'))

    @property
    def low_stock(self):
        return self.reorder_level is not None and is_low_stock(self.quantity, self.reorder_level)

    def __str__(self):
        return self.sku


def generate_bom_code():
    return f'BOM-{uuid.uuid4().hex[:8].upper()}'


def generate_production_number():
    return f'MO-{uuid.uuid4().hex.upper()}'


class BillOfMaterials(TimeStampedModel):
    bom_code = models.CharField(max_length=50, unique=True, default=generate_bom_code)
    name = models.CharField(max_length=255, db_index=True)
    finished_product = models.ForeignKey(
        'inventory.Product', on_delete=models.PROTECT, related_name='boms',
    )
    base_output_qty = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('1'),
        validators=[MinValueValidator(QUANTITY_PRECISION)],
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['name', 'pk']
        verbose_name = 'bill of materials'
        verbose_name_plural = 'bills of materials'
        constraints = [
            models.UniqueConstraint(Lower(Trim('bom_code')), name='mfg_bom_code_ci_unique'),
            models.CheckConstraint(condition=Q(base_output_qty__gt=0), name='mfg_bom_base_output_positive'),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_bom
        validate_bom(self)

    def __str__(self):
        return f'{self.bom_code} — {self.name}'


class BOMComponent(TimeStampedModel):
    class QuantityBasis(models.TextChoices):
        NET = 'net', 'Net'
        GROSS = 'gross', 'Gross'

    bom = models.ForeignKey(BillOfMaterials, on_delete=models.CASCADE, related_name='components')
    line_number = models.PositiveIntegerField()
    raw_material = models.ForeignKey(
        'inventory.Product', on_delete=models.PROTECT, related_name='bom_component_usages',
        limit_choices_to={'product_type_id': RAW_MATERIAL_TYPE},
    )
    unit = models.ForeignKey('inventory.UnitOfMeasure', on_delete=models.PROTECT, related_name='bom_components')
    qty_per_base_output = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(QUANTITY_PRECISION)],
    )
    wastage_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('100'))],
    )
    quantity_basis = models.CharField(max_length=10, choices=QuantityBasis.choices, default=QuantityBasis.NET)
    issue_multiple = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
    )

    class Meta:
        ordering = ['line_number', 'pk']
        verbose_name = 'BOM component'
        constraints = [
            models.UniqueConstraint(fields=['bom', 'line_number'], name='mfg_bom_component_line_unique'),
            models.UniqueConstraint(fields=['bom', 'raw_material'], name='mfg_bom_component_material_unique'),
            models.CheckConstraint(condition=Q(line_number__gt=0), name='mfg_bom_component_line_positive'),
            models.CheckConstraint(condition=Q(qty_per_base_output__gt=0), name='mfg_bom_component_qty_positive'),
            models.CheckConstraint(
                condition=Q(wastage_percent__gte=0, wastage_percent__lte=100),
                name='mfg_bom_component_wastage_bounds',
            ),
            models.CheckConstraint(
                condition=Q(quantity_basis__in=['net', 'gross']),
                name='mfg_bom_component_basis_valid',
            ),
            models.CheckConstraint(
                condition=~(Q(quantity_basis='gross') & Q(wastage_percent__gte=100)),
                name='mfg_bom_component_gross_lt_100',
            ),
            models.CheckConstraint(condition=Q(issue_multiple__gte=0), name='mfg_bom_component_multiple_nonneg'),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_bom_component
        validate_bom_component(self)

    def required_quantity(self, output_qty, *, base_output_qty=None):
        """Return (issued_in_component_unit, issued_in_stock_unit) for output_qty."""
        from .services.services import calculate_bom_component_quantity
        return calculate_bom_component_quantity(self, output_qty, base_output_qty=base_output_qty)

    def __str__(self):
        return f'{self.bom.bom_code} / {self.line_number}'


class ProductionOrder(TimeStampedModel):
    order_number = models.CharField(max_length=50, unique=True, default=generate_production_number, editable=False)
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.PROTECT, related_name='production_orders')
    bom = models.ForeignKey(BillOfMaterials, on_delete=models.PROTECT, related_name='production_orders')
    finished_product = models.ForeignKey(
        'inventory.Product', on_delete=models.PROTECT, related_name='production_orders',
    )
    planned_qty = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(QUANTITY_PRECISION)],
    )
    actual_good_qty = models.DecimalField(
        max_digits=18, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0'))],
    )
    order_date = models.DateField(default=timezone.localdate)
    notes = models.TextField(blank=True)
    is_completed = models.BooleanField(default=False, editable=False)
    completed_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ['-order_date', '-pk']
        verbose_name = 'production order'
        constraints = [
            models.CheckConstraint(condition=Q(planned_qty__gt=0), name='mfg_production_planned_positive'),
            models.CheckConstraint(
                condition=Q(actual_good_qty__isnull=True) | Q(actual_good_qty__gte=0),
                name='mfg_production_actual_nonneg',
            ),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_production_order
        validate_production_order(self)

    def __str__(self):
        return self.order_number


class ProductionMaterialLine(TimeStampedModel):
    production_order = models.ForeignKey(ProductionOrder, on_delete=models.CASCADE, related_name='items')
    line_number = models.PositiveIntegerField()
    raw_material = models.ForeignKey(
        'inventory.Product', on_delete=models.PROTECT, related_name='production_material_lines',
        limit_choices_to={'product_type_id': RAW_MATERIAL_TYPE},
    )
    unit = models.ForeignKey('inventory.UnitOfMeasure', on_delete=models.PROTECT, related_name='production_material_lines')
    planned_qty = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(QUANTITY_PRECISION)],
    )
    actual_qty = models.DecimalField(
        max_digits=18, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0'))],
    )

    class Meta:
        ordering = ['line_number', 'pk']
        verbose_name = 'production material line'
        constraints = [
            models.UniqueConstraint(fields=['production_order', 'line_number'], name='mfg_prod_line_unique'),
            models.UniqueConstraint(fields=['production_order', 'raw_material'], name='mfg_prod_material_unique'),
            models.CheckConstraint(condition=Q(line_number__gt=0), name='mfg_prod_line_positive'),
            models.CheckConstraint(condition=Q(planned_qty__gt=0), name='mfg_prod_planned_positive'),
            models.CheckConstraint(
                condition=Q(actual_qty__isnull=True) | Q(actual_qty__gte=0),
                name='mfg_prod_actual_nonneg',
            ),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_production_material_line
        validate_production_material_line(self)

    def __str__(self):
        return f'{self.production_order.order_number} / {self.line_number}'
