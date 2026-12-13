"""Inventory domain rules, option builders, and barcode query/document helpers."""

from decimal import Decimal, ROUND_HALF_UP, localcontext

from django.conf import settings
from django.core.exceptions import ValidationError as ModelValidationError
from django.db.models import Case, Q, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from common.models import ProductStatus
from people.models import Party

from .barcodes import print_document, retail_barcode
from ..models import (
    RAW_MATERIAL_TYPE, Brand, Currency, Product, ProductCategory, ProductType, UnitOfMeasure,
)


def validate_unit_of_measure(unit):
    """Validate single-level UOM hierarchy and root conversion factor."""
    errors = {}
    if unit.base_unit_id is None:
        if unit.conversion_factor != Decimal('1'):
            errors['conversion_factor'] = 'A base unit without a parent must have conversion factor 1.'
    else:
        if unit.pk and unit.base_unit_id == unit.pk:
            errors['base_unit'] = 'A unit cannot reference itself as its base unit.'
        elif unit.base_unit.base_unit_id is not None:
            errors['base_unit'] = 'Choose a root base unit, not another derived unit.'
        elif unit.pk and unit.derived_units.exists():
            errors['base_unit'] = 'A unit that other units convert into cannot itself have a base unit.'
    if errors:
        raise ModelValidationError(errors)


def convert_unit_quantity(source_unit, quantity, target_unit):
    """Convert quantity from source_unit to a compatible target_unit."""
    if target_unit is None or not source_unit.is_compatible_with(target_unit):
        raise ModelValidationError({
            'unit': f'Unit {source_unit.code} is not compatible with {target_unit.code if target_unit else "target unit"}.',
        })
    if source_unit.pk == target_unit.pk:
        return Decimal(quantity)
    with localcontext() as context:
        context.prec = 50
        converted = Decimal(quantity) * Decimal(source_unit.conversion_factor) / Decimal(target_unit.conversion_factor)
        return converted.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)


def validate_currency(currency):
    """Ensure the configured base currency keeps an exchange rate of 1."""
    if currency.code == settings.INVENTORY_BASE_CURRENCY and currency.exchange_rate != Decimal('1'):
        raise ModelValidationError({'exchange_rate': 'The base currency exchange rate must be 1.'})


def validate_product(product):
    """Normalize text fields and validate product pricing, supplier, variant, and type rules."""
    errors = {}
    for field in ('sku', 'name'):
        value = getattr(product, field)
        if isinstance(value, str):
            setattr(product, field, value.strip())
            if not value.strip():
                errors[field] = 'This field cannot be blank.'
    if not isinstance(product.attributes, dict):
        errors['attributes'] = 'Product attributes must be a JSON object.'
    if product.promo_start_date and product.promo_end_date and product.promo_end_date < product.promo_start_date:
        errors['promo_end_date'] = 'Choose an end date on or after the start date.'
    if product.supplier_id:
        party_model = product._meta.get_field('supplier').related_model
        eligible = party_model.objects.filter(pk=product.supplier_id, is_supplier=True).exists()
        if not eligible and (product._state.adding or not Product.objects.filter(
            pk=product.pk, supplier_id=product.supplier_id,
        ).exists()):
            errors['supplier'] = 'Choose a non-deleted party marked as a supplier.'
    if product.variant_of_id:
        try:
            parent = product.variant_of
        except Product.DoesNotExist:
            parent = None
        if product.pk and product.variant_of_id == product.pk:
            errors['variant_of'] = 'A product cannot be its own parent.'
        elif parent is None:
            errors['variant_of'] = 'Choose an existing base product.'
        elif parent.variant_of_id:
            errors['variant_of'] = 'Choose a base product, not another variant.'
        elif parent.has_variants and not product.variant_key:
            errors['variant_of'] = 'Add this variant from the base product’s variant matrix.'
        elif product.pk and product.variants.exists():
            errors['variant_of'] = 'A product with variants cannot itself become a variant.'
        elif parent.product_type_id != product.product_type_id:
            errors['variant_of'] = 'A variant must have the same product type as its parent.'
    if product.pk and product.variants.exclude(product_type_id=product.product_type_id).exists():
        errors['product_type'] = 'The product type must match its existing variants.'
    if product.is_in_house_production and product.product_type_id == RAW_MATERIAL_TYPE:
        errors['is_in_house_production'] = 'Raw materials cannot be marked for in-house production.'
    if product.product_type_id:
        try:
            is_combo = product.product_type.uses_components
        except ProductType.DoesNotExist:
            is_combo = False  # Foreign-key validation reports a missing type.
        if is_combo and product.variant_of_id:
            errors['variant_of'] = 'A combo is a standalone product.'
        if is_combo and product.is_in_house_production:
            errors['is_in_house_production'] = 'Combo stock is supplied by its components.'
        if product.pk and Product.objects.filter(pk=product.pk).exclude(
            product_type__uses_components=is_combo,
        ).exists():
            errors['product_type'] = 'Create a separate product to switch between product stock and component stock.'
    if errors:
        raise ModelValidationError(errors)


def product_is_promo_active(product, date):
    """Return True if product has a positive promo price active on date."""
    return (
        product.promo_price is not None and product.promo_price > 0
        and (product.promo_start_date is None or product.promo_start_date <= date)
        and (product.promo_end_date is None or date <= product.promo_end_date)
    )


def _format_choices(queryset, value_field='pk', include_code=False):
    fields = [value_field, 'name'] + (['code'] if include_code and value_field != 'code' else [])
    return [
        {
            'value': row[value_field],
            'label': f"{row['name']} ({row['code']})" if include_code else row['name'],
        }
        for row in queryset.order_by('name', 'pk').values(*fields)
    ]


def supplier_choices(product=None):
    """Return supplier dropdown choices, keeping a historical supplier visible on edit."""
    if product is None:
        suppliers = Party.objects.filter(is_supplier=True)
    else:
        suppliers = Party.all_objects.filter(Q(is_deleted=False, is_supplier=True) | Q(pk=product.supplier_id))
    choices = []
    for supplier in suppliers.order_by('name', 'pk'):
        label = f'{supplier.name} ({supplier.code})'
        if supplier.is_deleted or not supplier.is_supplier:
            label += ' (unavailable)'
        choices.append({'value': supplier.pk, 'label': label})
    return choices


def product_form_options(product=None, *, include_component_cost=False):
    """Build reference dropdown options for product creation or editing."""
    from .combos import component_options

    base_products = Product.objects.regular_products().stock_products().filter(variant_of__isnull=True)
    if product is not None:
        base_products = Product.objects.none() if product.variants.exists() else base_products.exclude(pk=product.pk)
        if product.variant_key:
            base_products = Product.objects.filter(pk=product.variant_of_id)

    return {
        'product_type': [
            {'value': row['code'], 'label': row['name'], **({'uses_components': True} if row['uses_components'] else {})}
            for row in ProductType.objects.exclude(code=RAW_MATERIAL_TYPE).values('code', 'name', 'uses_components')
        ],
        'combo_components': component_options(product, include_cost=include_component_cost),
        'status': _format_choices(ProductStatus.objects.all(), 'code'),
        'category': _format_choices(ProductCategory.objects.all()),
        'brand': _format_choices(Brand.objects.all()),
        'unit': _format_choices(UnitOfMeasure.objects.all(), include_code=True),
        'supplier': supplier_choices(product),
        'currency': _format_choices(Currency.objects.all(), 'code', include_code=True),
        'variant_of': [
            {'value': row['pk'], 'label': f"{row['sku']} — {row['name']}"}
            for row in base_products.order_by('name', 'pk').values('pk', 'sku', 'name')
        ],
    }


def product_edit_form_options(pk):
    """Return reference dropdown options for editing a specific regular product."""
    product = get_object_or_404(Product.objects.regular_products(), pk=pk)
    return product_form_options(product, include_component_cost=True)


def unit_of_measure_base_options(pk=None):
    """Return eligible root base-unit options for creating or editing a unit of measure."""
    queryset = UnitOfMeasure.objects.filter(is_active=True, base_unit__isnull=True)
    if pk is not None:
        unit = get_object_or_404(UnitOfMeasure, pk=pk)
        queryset = UnitOfMeasure.objects.none() if unit.derived_units.exists() else queryset.exclude(pk=unit.pk)
    return {
        'base_unit': [
            {'value': row['pk'], 'label': f"{row['name']} ({row['code']})"}
            for row in queryset.order_by('name', 'pk').values('pk', 'name', 'code')
        ],
    }


def search_products_for_barcode(query, *, exact=False):
    """Search regular products for barcode label printing, supporting exact scanner matching."""
    query = query.strip()
    if len(query) < (1 if exact else 2) or len(query) > 255:
        return []
    identity = Q(barcode__iexact=query) | Q(sku__iexact=query)
    products = Product.objects.regular_products().transaction_products()
    if exact:
        # Some scanners report UPC-A with the equivalent EAN-13 leading zero.
        if (len(query) == 12 or query.startswith('0')) and retail_barcode(query) is not None:
            alternate = '0' + query if len(query) == 12 else query[1:]
            identity |= Q(barcode=alternate) | Q(sku=alternate)
        products = products.filter(identity).order_by('name', 'pk')
    else:
        products = products.filter(
            Q(name__icontains=query) | Q(sku__icontains=query) | Q(barcode__icontains=query),
        ).order_by(Case(When(identity, then=Value(0)), default=Value(1)), 'name', 'pk')
    today = timezone.localdate()
    return [
        {
            'id': product.pk, 'name': product.name, 'sku': product.sku, 'code': product.label_code,
            'price': str(product.sale_price), 'currency': product.currency_id,
            'promo_price': str(product.promo_price) if product.promo_price is not None else None,
            'has_active_promo': product.has_active_promo(today),
        }
        for product in products[:20]
    ]


def prepare_barcode_print_document(job):
    """Load catalog products for a validated print job and build the barcode label layout."""
    items = job['items']
    products = Product.objects.regular_products().transaction_products().select_related('currency').in_bulk(
        [item['product_id'] for item in items],
    )
    if len(products) != len(items):
        raise ValidationError({'items': 'Remove products that are no longer in the catalog.'})
    try:
        return print_document(items, products, job['label_config'], job['paper_config']['layout'])
    except ValueError as exc:
        raise ValidationError({'items': str(exc)}) from exc
