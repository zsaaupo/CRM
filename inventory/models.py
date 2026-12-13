import uuid
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower, Trim
from common.models import ProductStatus, TimeStampedModel
from .product_descriptions import HTMLField


RAW_MATERIAL_TYPE = 'raw-material'


class ProductQuerySet(models.QuerySet):
    def regular_products(self):
        return self.exclude(product_type_id=RAW_MATERIAL_TYPE)

    def stock_products(self):
        return self.filter(product_type__uses_components=False, has_variants=False)

    def transaction_products(self):
        return self.filter(has_variants=False, variant_retired=False)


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
        from .services.services import convert_unit_quantity
        return convert_unit_quantity(self, quantity, target_unit)

    def clean(self):
        super().clean()
        from .services.services import validate_unit_of_measure
        validate_unit_of_measure(self)

    def __str__(self):
        return f'{self.name} ({self.code})'


class ProductType(TimeStampedModel):
    code = models.SlugField(max_length=32, unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    uses_components = models.BooleanField(default=False, editable=False)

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
        from .services.services import validate_currency
        validate_currency(self)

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
    has_variants = models.BooleanField(default=False, editable=False)
    variant_options = models.JSONField(default=list, blank=True, editable=False)
    variant_version = models.PositiveIntegerField(default=0, editable=False)
    variant_key = models.TextField(blank=True, editable=False)
    variant_auto_sku = models.BooleanField(default=False, editable=False)
    variant_cost_adjustment = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'), editable=False)
    variant_price_adjustment = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'), editable=False)
    variant_retired = models.BooleanField(default=False, editable=False)
    description = models.TextField(blank=True)
    description_html = HTMLField(blank=True, null=True)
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
                condition=Q(has_variants=False) | Q(variant_of__isnull=True, is_in_house_production=False),
                name='inventory_product_variant_parent_valid',
            ),
            models.CheckConstraint(
                condition=Q(variant_key='') | Q(variant_of__isnull=False),
                name='inventory_product_variant_key_has_parent',
            ),
            models.UniqueConstraint(
                fields=['variant_of', 'variant_key'], condition=~Q(variant_key=''),
                name='inventory_product_variant_combination_unique',
            ),
            models.CheckConstraint(
                condition=~Q(product_type_id=RAW_MATERIAL_TYPE, is_in_house_production=True),
                name='inventory_product_not_raw_in_house',
            ),
        ]

    def clean(self):
        super().clean()
        from .services.services import validate_product
        validate_product(self)

    def __str__(self):
        return f'{self.sku} — {self.name}'

    @property
    def label_code(self):
        return self.barcode if self.barcode.strip() else self.sku

    @property
    def display_image(self):
        if not self.image and self.variant_of_id:
            return self.variant_of.image
        return self.image

    @property
    def can_transact(self):
        return not (self.has_variants or self.variant_retired)

    def has_active_promo(self, date):
        from .services.services import product_is_promo_active
        return product_is_promo_active(self, date)


class ProductComponent(models.Model):
    combo = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='components')
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='combo_memberships')
    unit = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0.000001'))])

    class Meta:
        ordering = ['product_id']
        constraints = [
            models.UniqueConstraint(fields=['combo', 'product'], name='inventory_combo_component_unique'),
            models.CheckConstraint(condition=~Q(combo=F('product')), name='inventory_combo_component_distinct'),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='inventory_combo_component_positive'),
        ]


class ProductCustomField(TimeStampedModel):
    class Kind(models.TextChoices):
        TEXT = 'text', 'Text'
        NUMBER = 'number', 'Number'
        TEXTAREA = 'textarea', 'Textarea'
        SELECT = 'select', 'Select'
        MULTI_SELECT = 'multi_select', 'Multi-select'
        CHECKBOX = 'checkbox', 'Yes / No'
        RADIO = 'radio', 'Radio buttons'
        DATE = 'date', 'Date'

    key = models.SlugField(max_length=40, unique=True)
    label = models.CharField(max_length=120)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    options = models.JSONField(blank=True, default=list)
    default_value = models.JSONField(blank=True, null=True)
    grid_span = models.PositiveSmallIntegerField(default=6, validators=[MinValueValidator(1), MaxValueValidator(12)])
    required = models.BooleanField(default=False)
    admin_only = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['pk']
        default_permissions = ('view', 'add', 'change')
        permissions = [('access_admin_productcustomfields', 'Can access admin-only product custom fields')]
        constraints = [
            models.CheckConstraint(condition=Q(grid_span__gte=1, grid_span__lte=12),
                                   name='inventory_product_field_grid_span_range'),
        ]

    def __str__(self):
        return self.label


class ProductCustomFieldValue(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='custom_field_values')
    field = models.ForeignKey(ProductCustomField, on_delete=models.PROTECT)
    value = models.JSONField()

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=['product', 'field'], name='inventory_one_value_per_product_field'),
        ]
