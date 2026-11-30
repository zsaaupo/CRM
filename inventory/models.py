import uuid
from decimal import Decimal, ROUND_HALF_UP, localcontext

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower, Trim
from common.models import ProductStatus, TimeStampedModel


RAW_MATERIAL_TYPE = 'raw-material'


class ProductQuerySet(models.QuerySet):
    def regular_products(self):
        return self.exclude(product_type_id=RAW_MATERIAL_TYPE)


class ProductCategory(TimeStampedModel):
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=40, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'pk']
        verbose_name_plural = 'product categories'

    def __str__(self):
        return self.name


class Brand(TimeStampedModel):
    name = models.CharField(max_length=150, unique=True)
    website = models.URLField(blank=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name


class UnitOfMeasure(TimeStampedModel):
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20, unique=True, help_text='Examples: PCS, KG, L, HOUR.')
    base_unit = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='derived_units',
        help_text='Optional base unit for conversions (e.g. KG for Gram).',
    )
    conversion_factor = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('1'),
        validators=[MinValueValidator(Decimal('0.000001'))],
        help_text='How many base units equal one unit of this measure.',
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [
            models.CheckConstraint(condition=Q(conversion_factor__gt=0), name='inventory_uom_factor_positive'),
            models.CheckConstraint(condition=Q(base_unit__isnull=True) | ~Q(base_unit=F('pk')), name='inventory_uom_not_own_base'),
            models.CheckConstraint(
                condition=Q(base_unit__isnull=False) | Q(conversion_factor=Decimal('1')),
                name='inventory_uom_root_factor_one',
            ),
        ]

    @property
    def root_unit_id(self):
        return self.base_unit_id or self.pk

    def is_compatible_with(self, other):
        return other is not None and self.root_unit_id == other.root_unit_id

    def convert_to(self, quantity, target_unit):
        if target_unit is None or not self.is_compatible_with(target_unit):
            raise ValidationError({'unit': f'Unit {self.code} is not compatible with {target_unit.code if target_unit else "target unit"}.'})
        if self.pk == target_unit.pk:
            return Decimal(quantity)
        with localcontext() as context:
            context.prec = 50
            converted = Decimal(quantity) * Decimal(self.conversion_factor) / Decimal(target_unit.conversion_factor)
            return converted.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)

    def clean(self):
        super().clean()
        errors = {}
        if self.base_unit_id is None:
            if self.conversion_factor != Decimal('1'):
                errors['conversion_factor'] = 'A base unit without a parent must have conversion factor 1.'
        else:
            if self.pk and self.base_unit_id == self.pk:
                errors['base_unit'] = 'A unit cannot reference itself as its base unit.'
            elif self.base_unit.base_unit_id is not None:
                errors['base_unit'] = 'Choose a root base unit, not another derived unit.'
            elif self.pk and self.derived_units.exists():
                errors['base_unit'] = 'A unit that other units convert into cannot itself have a base unit.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.name} ({self.code})'


class ProductType(TimeStampedModel):
    code = models.SlugField(max_length=32, unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name


class Currency(TimeStampedModel):
    code = models.CharField(max_length=3, unique=True, validators=[RegexValidator(
        r'\A[A-Z]{3}\Z', 'Use a three-letter uppercase currency code, e.g. BDT or USD.')])
    name = models.CharField(max_length=100)
    symbol = models.CharField(max_length=10, blank=True)
    # NULL preserves legacy currencies whose exchange rate is not yet known.
    exchange_rate = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True,
                                        validators=[MinValueValidator(Decimal('0.00000001'))])
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'pk']
        verbose_name_plural = 'currencies'
        constraints = [models.CheckConstraint(
            condition=Q(exchange_rate__isnull=True) | Q(exchange_rate__gt=0),
            name='inventory_currency_rate_positive')]

    def clean(self):
        super().clean()
        from django.conf import settings
        if self.code == settings.INVENTORY_BASE_CURRENCY and self.exchange_rate != Decimal('1'):
            raise ValidationError({'exchange_rate': 'The base currency exchange rate must be 1.'})

    def __str__(self):
        return f'{self.name} ({self.code})'


class Product(TimeStampedModel):
    objects = ProductQuerySet.as_manager()

    # Identification and classification. Each sellable variant gets its own SKU.
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    sku = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=255, db_index=True)
    barcode = models.CharField(max_length=64, blank=True)
    product_type = models.ForeignKey(ProductType, to_field='code', on_delete=models.PROTECT, default='goods', related_name='products')
    status = models.ForeignKey(ProductStatus, to_field='code', on_delete=models.PROTECT, default='draft', related_name='products')
    category = models.ForeignKey(ProductCategory, on_delete=models.PROTECT, null=True, blank=True, related_name='products')
    brand = models.ForeignKey(Brand, on_delete=models.PROTECT, null=True, blank=True, related_name='products')
    unit = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT, related_name='products')
    supplier = models.ForeignKey('people.Party', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='supplied_products')
    variant_of = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='variants')
    description = models.TextField(blank=True)
    image = models.ImageField(upload_to='products_image/', blank=True)
    manufacturer = models.CharField(max_length=150, blank=True)
    manufacturer_part_number = models.CharField(max_length=100, blank=True)
    attributes = models.JSONField(default=dict, blank=True, help_text='Variant/specification values, e.g. {"color": "blue", "size": "M"}.')

    # Catalog defaults. Transaction prices and tax rules belong on order/invoice lines.
    currency = models.ForeignKey(Currency, to_field='code', on_delete=models.PROTECT, related_name='products')
    cost_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'), validators=[MinValueValidator(0)])
    sale_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'), validators=[MinValueValidator(0)])
    promo_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                      validators=[MinValueValidator(Decimal('0.0001'))])
    promo_start_date = models.DateField(null=True, blank=True)
    promo_end_date = models.DateField(null=True, blank=True)
    minimum_sale_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    Whole_sale_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    product_tax = models.DecimalField(max_digits=7, decimal_places=4, default=Decimal('0'), validators=[MinValueValidator(0), MaxValueValidator(100)])
    is_returnable = models.BooleanField(default=True)
    is_featured = models.BooleanField(default=False, help_text='Show in the featured POS catalog.')
    is_in_house_production = models.BooleanField(
        default=False, help_text='Allow Bills of Materials and production orders for this product.',
    )

    class Meta:
        ordering = ['name', 'pk']
        constraints = [
            models.UniqueConstraint(Lower(Trim('sku')), name='inventory_product_sku_ci_unique'),
            models.UniqueConstraint(fields=['barcode'], condition=~Q(barcode=''), name='inventory_product_barcode_unique'),
            models.CheckConstraint(condition=Q(cost_price__gte=0) & Q(sale_price__gte=0) & (Q(minimum_sale_price__isnull=True) | Q(minimum_sale_price__gte=0)) & (Q(Whole_sale_price__isnull=True) | Q(Whole_sale_price__gte=0)), name='inventory_product_prices_nonneg'),
            models.CheckConstraint(condition=Q(minimum_sale_price__isnull=True) | Q(sale_price__gte=F('minimum_sale_price')), name='inventory_product_price_floor'),
            models.CheckConstraint(condition=Q(promo_price__isnull=True) | Q(promo_price__gt=0),
                                   name='inventory_product_promo_positive'),
            models.CheckConstraint(
                condition=Q(promo_start_date__isnull=True) | Q(promo_end_date__isnull=True)
                | Q(promo_start_date__lte=F('promo_end_date')),
                name='inventory_product_promo_date_order',
            ),
            models.CheckConstraint(condition=Q(product_tax__gte=0, product_tax__lte=100), name='inventory_product_tax_bounds'),
            models.CheckConstraint(condition=Q(variant_of__isnull=True) | ~Q(variant_of=F('pk')), name='inventory_product_not_own_variant'),
            models.CheckConstraint(
                condition=~Q(product_type_id=RAW_MATERIAL_TYPE, is_in_house_production=True),
                name='inventory_product_not_raw_in_house',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        for field in ('sku', 'name'):
            value = getattr(self, field)
            if isinstance(value, str):
                setattr(self, field, value.strip())
                if not value.strip():
                    errors[field] = 'This field cannot be blank.'
        if not isinstance(self.attributes, dict):
            errors['attributes'] = 'Product attributes must be a JSON object.'
        if self.promo_start_date and self.promo_end_date and self.promo_end_date < self.promo_start_date:
            errors['promo_end_date'] = 'Choose an end date on or after the start date.'
        if self.supplier_id:
            party_model = self._meta.get_field('supplier').related_model
            eligible = party_model.objects.filter(pk=self.supplier_id, is_supplier=True).exists()
            if not eligible and (self._state.adding or not Product.objects.filter(
                pk=self.pk, supplier_id=self.supplier_id,
            ).exists()):
                errors['supplier'] = 'Choose a non-deleted party marked as a supplier.'
        if self.variant_of_id:
            try:
                parent = self.variant_of
            except Product.DoesNotExist:
                parent = None
            if self.pk and self.variant_of_id == self.pk:
                errors['variant_of'] = 'A product cannot be its own parent.'
            elif parent is None:
                errors['variant_of'] = 'Choose an existing base product.'
            elif parent.variant_of_id:
                errors['variant_of'] = 'Choose a base product, not another variant.'
            elif self.pk and self.variants.exists():
                errors['variant_of'] = 'A product with variants cannot itself become a variant.'
            elif parent.product_type_id != self.product_type_id:
                errors['variant_of'] = 'A variant must have the same product type as its parent.'
        if self.pk and self.variants.exclude(product_type_id=self.product_type_id).exists():
            errors['product_type'] = 'The product type must match its existing variants.'
        if self.is_in_house_production and self.product_type_id == RAW_MATERIAL_TYPE:
            errors['is_in_house_production'] = 'Raw materials cannot be marked for in-house production.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.sku} — {self.name}'

    @property
    def label_code(self):
        return self.barcode if self.barcode.strip() else self.sku

    def has_active_promo(self, date):
        return (self.promo_price is not None and self.promo_price > 0
                and (self.promo_start_date is None or self.promo_start_date <= date)
                and (self.promo_end_date is None or date <= self.promo_end_date))
