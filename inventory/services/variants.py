"""Build a purchased product's variant matrix while preserving sellable product IDs."""

import json
import re
from decimal import Decimal
from itertools import product as cartesian_product
from math import prod
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce, Lower, Trim
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from audit_log.services.services import record_activities
from inventory.models import Product
from warehouse.models import Stock
from warehouse.scope import scoped_queryset, warehouse_scope


SHARED_FIELDS = (
    'product_type', 'status', 'category', 'brand', 'unit', 'supplier', 'currency', 'product_tax',
    'promo_price', 'promo_start_date', 'promo_end_date', 'minimum_sale_price', 'Whole_sale_price',
    'is_returnable', 'is_featured',
)
MANAGED_CHILD_FIELDS = (
    *SHARED_FIELDS, 'variant_of', 'name', 'sku', 'attributes', 'cost_price', 'sale_price', 'is_in_house_production',
)


class VariantConflict(APIException):
    status_code = 409
    default_detail = 'This product or its variants changed. Reload it before saving again.'
    default_code = 'variant_conflict'


class OptionValueInput(serializers.Serializer):
    id = serializers.RegexField(r'\A[A-Za-z0-9_-]+\Z', max_length=64)
    label = serializers.CharField(max_length=100)


class OptionInput(serializers.Serializer):
    id = serializers.RegexField(r'\A[A-Za-z0-9_-]+\Z', max_length=64)
    name = serializers.CharField(max_length=100)
    values = OptionValueInput(many=True, allow_empty=False)


class OverrideInput(serializers.Serializer):
    values = serializers.DictField(child=serializers.CharField(max_length=64))
    manual_item_code = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    additional_cost = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True)
    additional_price = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True)


def combination_limit():
    return settings.INVENTORY_VARIANT_LIMIT


def validate_options(raw):
    serializer = OptionInput(data=raw, many=True, allow_empty=False, max_length=combination_limit())
    if not serializer.is_valid():
        raise ValidationError({'variant_options': serializer.errors})
    options = serializer.validated_data
    names, ids = set(), set()
    for index, option in enumerate(options):
        name, option_id = option['name'].casefold(), option['id']
        if name in names or option_id in ids:
            raise ValidationError({'variant_options': {index: 'Each option must have a unique name and ID.'}})
        names.add(name)
        ids.add(option_id)
        labels = {value['label'].casefold() for value in option['values']}
        value_ids = {value['id'] for value in option['values']}
        if min(len(labels), len(value_ids)) != len(option['values']):
            raise ValidationError({'variant_options': {index: 'Each value must have a unique label and ID within its option.'}})
    if prod(len(option['values']) for option in options) > combination_limit():
        raise ValidationError({'variant_options': f'Use at most {combination_limit()} variant combinations.'})
    return options


def combination_key(values):
    return json.dumps(sorted(values.items()), separators=(',', ':'))


def combinations(options):
    for values in cartesian_product(*(option['values'] for option in options)):
        selection = {option['id']: value['id'] for option, value in zip(options, values)}
        attributes = {option['name']: value['label'] for option, value in zip(options, values)}
        yield combination_key(selection), selection, attributes


def validate_overrides(raw, options):
    serializer = OverrideInput(data=raw, many=True, max_length=combination_limit())
    if not serializer.is_valid():
        raise ValidationError({'variant_overrides': serializer.errors})
    expected = {key for key, _, _ in combinations(options)}
    overrides = {}
    for index, override in enumerate(serializer.validated_data):
        key = combination_key(override['values'])
        if key not in expected or key in overrides:
            raise ValidationError({'variant_overrides': {index: 'Choose one value per option and submit each combination once.'}})
        overrides[key] = override
    return overrides


def automatic_sku(name, parent_sku, values):
    code = f'{name}-{parent_sku}'
    if len(code) <= 64 and re.fullmatch(r'[ -~]+', code):
        return code
    prefix = re.sub(r'[^A-Za-z0-9_-]', '', parent_sku)[:24] or 'SKU'
    suffix = '-'.join(f'{option[-6:]}_{value[-6:]}' for option, value in sorted(values.items()))
    return f'{prefix}-{suffix[-39:]}'


def claim_product_edit(instance, expected_version):
    # Even a legacy write must not overwrite a matrix enabled by a concurrent request.
    if not Product.objects.filter(pk=instance.pk, variant_version=expected_version).update(
        variant_version=F('variant_version'),
    ):
        raise VariantConflict()
    return Product.objects.get(pk=instance.pk)


def stock_or_open_transactions(item):
    return (
        item.stocks.filter(quantity__gt=0).exists()
        or item.purchase_order_items.filter(purchase_order__is_received=False).exists()
        or item.sales_order_items.filter(sales_order__is_completed=False).exists()
        or item.sales_quotation_items.filter(quotation__status__in=('draft', 'issued', 'accepted')).exists()
        or item.chalan_items.exclude(chalan__delivery__status__in=('delivered', 'returned', 'cancelled')).exists()
        or item.warehouse_transfer_items.filter(transfer__is_completed=False).exists()
        or item.stock_adjustment_items.filter(adjustment__is_completed=False).exists()
        or item.stock_count_items.filter(stock_count__status='pending').exists()
        or item.sales_order_items.filter(return_items__sales_return__is_completed=False).exists()
        or item.purchase_order_items.filter(return_items__purchase_return__is_completed=False).exists()
        or item.production_orders.filter(is_completed=False).exists()
        or item.combo_memberships.exists()
    )


def validate_conversion(item):
    if item.variants.exists():
        raise ValidationError({'has_variants': 'This product already has manually linked variants. Continue managing that family through its child products.'})
    if stock_or_open_transactions(item) or item.reorder_levels.exists() or item.boms.filter(is_active=True).exists():
        raise ValidationError({
            'has_variants': 'Resolve stock, reorder levels, active bills of materials and open transactions before converting this product.',
        })
    returnable_sales = item.sales_order_items.filter(sales_order__is_completed=True).annotate(
        returned=Coalesce(Sum('return_items__quantity', filter=Q(return_items__sales_return__is_completed=True)), Decimal('0')),
    ).filter(returned__lt=F('quantity'))
    if returnable_sales.exists():
        raise ValidationError({'has_variants': 'Use a new matrix parent so outstanding returns can still post to this SKU.'})


def row_error(index, message):
    return ValidationError({'variants': {index: message}})


def build_variant_rows(parent, options, overrides, actor, user):
    existing = {child.variant_key: child for child in parent.variants.exclude(variant_key='').select_for_update()}
    rows = []
    used_skus = {parent.sku.strip().lower()}
    changing = []
    for index, (key, values, attributes) in enumerate(combinations(options)):
        override = overrides.get(key, {})
        child = existing.pop(key, None)
        if child is None:
            if not user.has_perm('inventory.add_product'):
                raise PermissionDenied('Adding new combinations requires permission to add products.')
            child = Product(variant_of=parent, variant_key=key, create_by=actor, variant_auto_sku=True)
        previous_sku = child.sku
        if 'manual_item_code' in override:
            child.variant_auto_sku = not override['manual_item_code']
            child.sku = override['manual_item_code'] or ''
        label = '/'.join(attributes.values())
        if child.variant_auto_sku:
            child.sku = automatic_sku(label, parent.sku, values)
        if child.sku.lower() in used_skus:
            raise row_error(index, f'The SKU {child.sku} is repeated. Enter a unique item code.')
        used_skus.add(child.sku.lower())
        for key_name, field in (
            ('additional_cost', 'variant_cost_adjustment'), ('additional_price', 'variant_price_adjustment'),
        ):
            if key_name in override:
                setattr(child, field, override[key_name] or Decimal('0'))
        child.cost_price = parent.cost_price + child.variant_cost_adjustment
        child.sale_price = parent.sale_price + child.variant_price_adjustment
        child.name = f'{parent.name} - {label}'[:255]
        child.attributes = {**parent.attributes, **attributes}
        child.variant_retired = False
        child.variant_version += 1
        child.modified_by = actor
        for field in SHARED_FIELDS:
            setattr(child, field, getattr(parent, field))
        try:
            child.clean_fields()
            if child.minimum_sale_price is not None and child.sale_price < child.minimum_sale_price:
                raise ModelValidationError('The effective sale price falls below the minimum sale price.')
        except ModelValidationError as exc:
            raise row_error(index, exc.messages) from exc
        if child.pk and previous_sku != child.sku:
            changing.append(child)
        rows.append(child)

    siblings = [child.pk for child in rows if child.pk]
    conflicts = set(Product.objects.annotate(normalized_sku=Lower(Trim('sku'))).exclude(pk__in=siblings)
                    .filter(normalized_sku__in=[child.sku.lower() for child in rows])
                    .values_list('normalized_sku', flat=True))
    for index, child in enumerate(rows):
        if child.sku.lower() in conflicts:
            raise row_error(index, f'The SKU {child.sku} already exists. Enter a unique item code.')
    for child in existing.values():
        if not child.variant_retired and stock_or_open_transactions(child):
            raise ValidationError({'variant_options': f'Resolve stock and open transactions for {child.sku} before removing it.'})
    return rows, changing, [child for child in existing.values() if not child.variant_retired]


def save_variant_rows(parent, options, overrides, actor, user):
    rows, changing, retired = build_variant_rows(parent, options, overrides, actor, user)
    # Temporarily release previous codes so two surviving rows can exchange their SKUs atomically.
    for child in changing:
        Product.objects.filter(pk=child.pk).update(sku=f'variant-{uuid4().hex}')
    for index, child in enumerate(rows):
        try:
            with transaction.atomic():
                child.save()
        except IntegrityError as exc:
            raise row_error(index, 'Could not save the variant. Check its SKU and pricing.') from exc
        except ModelValidationError as exc:
            raise row_error(index, exc.messages) from exc
    Product.objects.filter(pk__in=[child.pk for child in retired]).update(
        variant_retired=True, variant_version=F('variant_version') + 1, modified_by=actor, updated_at=timezone.now(),
    )
    if retired:
        record_activities(retired, 'retired', actor=actor)


def family_details(parent, user):
    children = {row.variant_key: row for row in parent.variants.filter(variant_retired=False).exclude(variant_key='')}
    variants = []
    for key, values, attributes in combinations(parent.variant_options):
        child = children.get(key)
        if child is not None:
            image = child.display_image
            variants.append({
                'id': child.pk, 'name': child.name, 'sku': child.sku, 'values': values,
                'image': image.url if image else None,
                'label': '/'.join(attributes.values()), 'code_mode': 'auto' if child.variant_auto_sku else 'manual',
                'additional_cost': str(child.variant_cost_adjustment), 'additional_price': str(child.variant_price_adjustment),
                'cost_price': str(child.cost_price), 'sale_price': str(child.sale_price),
            })
    result = {'variant_options': parent.variant_options, 'variants': variants}
    if user is not None and user.has_perm('warehouse.view_stock'):
        try:
            scope = warehouse_scope(user)
        except PermissionDenied:
            return result
        total = scoped_queryset(Stock.objects.filter(product__variant_of=parent), scope).aggregate(total=Sum('quantity'))
        result['variant_stock'] = str(total['total'] or Decimal('0'))
    return result
