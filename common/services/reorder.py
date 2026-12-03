"""Warehouse-scoped reorder thresholds and stock alerts."""

from collections.abc import Mapping

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError

from account.permissions import HasRequiredPermissions, has_role_permissions
from inventory.models import Product
from raw_material.models import RawMaterial
from warehouse.models import WareHouse
from warehouse.scope import check_warehouse, lock_warehouse_scope, scoped_queryset, warehouse_scope

from ..models import ProductReorderLevel
from ..serializers import ReorderLevelSerializer
from .reorder_queries import alert_rows


PRODUCT_ALERT_PERMISSIONS = ('inventory.view_product', 'warehouse.view_stock')
PRODUCT_REORDER_ADD_PERMISSIONS = (*PRODUCT_ALERT_PERMISSIONS, 'inventory.add_product')
PRODUCT_REORDER_EDIT_PERMISSIONS = (*PRODUCT_ALERT_PERMISSIONS, 'inventory.change_product')
RAW_MATERIAL_ALERT_PERMISSIONS = ('raw_material.view_rawmaterial',)


def parse_product_reorder_levels(raw_levels, user):
    if raw_levels in (None, [], ''):
        return []
    if not isinstance(raw_levels, list):
        raise ValidationError({'reorder_levels': ['Enter reorder levels as a list.']})
    if not has_role_permissions(user, PRODUCT_REORDER_ADD_PERMISSIONS):
        raise PermissionDenied('You do not have permission to set product reorder levels.')
    scope = warehouse_scope(user)

    entries = []
    seen = set()
    errors = {}
    for index, item in enumerate(raw_levels):
        if not isinstance(item, Mapping):
            raise ValidationError({'reorder_levels': ['Each reorder level entry must be an object.']})
        raw_warehouse = item.get('warehouse')
        if isinstance(raw_warehouse, bool) or not (
            isinstance(raw_warehouse, int) or (isinstance(raw_warehouse, str) and raw_warehouse.isdigit())
        ):
            raise ValidationError({'reorder_levels': [f'Entry {index + 1}: choose a valid warehouse.']})
        warehouse_id = int(raw_warehouse)
        check_warehouse(scope, warehouse_id)
        if warehouse_id in seen:
            errors[str(warehouse_id)] = ['Choose each warehouse at most once.']
            continue
        seen.add(warehouse_id)

        raw_level = item.get('reorder_level')
        if raw_level in (None, ''):
            continue
        serializer = ReorderLevelSerializer(data={'reorder_level': raw_level})
        if not serializer.is_valid():
            errors[str(warehouse_id)] = serializer.errors.get('reorder_level', ['Enter a valid reorder level.'])
            continue
        entries.append((warehouse_id, serializer.validated_data['reorder_level']))

    active_ids = set(WareHouse.objects.filter(is_active=True, pk__in=seen).values_list('pk', flat=True))
    for warehouse_id in seen - active_ids:
        errors[str(warehouse_id)] = ['Choose an active warehouse.']
    if errors:
        raise ValidationError({'reorder_levels': errors})
    return entries


def save_product_reorder_levels(product, entries, user):
    """Save reorder levels inside the product creation transaction."""
    if not entries:
        return
    scope = lock_warehouse_scope(user)
    if not has_role_permissions(user, PRODUCT_REORDER_ADD_PERMISSIONS):
        raise PermissionDenied('You do not have permission to set product reorder levels.')
    warehouse_ids = [warehouse_id for warehouse_id, _ in entries]
    for warehouse_id in warehouse_ids:
        check_warehouse(scope, warehouse_id)
    warehouses = {
        warehouse.pk: warehouse
        for warehouse in WareHouse.objects.filter(is_active=True, pk__in=warehouse_ids)
    }
    missing = {str(warehouse_id): ['Choose an active warehouse.']
               for warehouse_id in warehouse_ids if warehouse_id not in warehouses}
    if missing:
        raise ValidationError({'reorder_levels': missing})
    ProductReorderLevel.objects.bulk_create([
        ProductReorderLevel(product=product, warehouse=warehouses[warehouse_id], reorder_level=level)
        for warehouse_id, level in entries
    ])


def _scoped_product_reorder_levels(product_id, warehouse_id, scope):
    warehouse = get_object_or_404(WareHouse.objects.filter(is_active=True), pk=warehouse_id)
    check_warehouse(scope, warehouse.pk, hide=True)
    product = get_object_or_404(Product.objects.regular_products().stock_products(), pk=product_id)
    return product.reorder_levels.filter(warehouse=warehouse)


def product_reorder_level(product_id, warehouse_id, scope):
    levels = _scoped_product_reorder_levels(product_id, warehouse_id, scope)
    return levels.values_list('reorder_level', flat=True).first()


@transaction.atomic
def update_product_reorder_level(user, product_id, warehouse_id, data):
    scope = lock_warehouse_scope(user)
    if not has_role_permissions(user, PRODUCT_REORDER_EDIT_PERMISSIONS):
        raise PermissionDenied(HasRequiredPermissions.message)
    levels = _scoped_product_reorder_levels(product_id, warehouse_id, scope)
    serializer = ReorderLevelSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    level = serializer.validated_data['reorder_level']
    if level is None:
        levels.delete()
    else:
        levels.update_or_create(product_id=product_id, warehouse_id=warehouse_id, defaults={'reorder_level': level})
    return level


def reorder_alert_queryset(user, scope):
    product_levels = ProductReorderLevel.objects.filter(product__in=Product.objects.regular_products())
    materials = RawMaterial.objects.all()
    if not has_role_permissions(user, PRODUCT_ALERT_PERMISSIONS):
        product_levels = product_levels.none()
    if not has_role_permissions(user, RAW_MATERIAL_ALERT_PERMISSIONS):
        materials = materials.none()

    products = alert_rows(scoped_queryset(product_levels, scope), 'product', require_stock=True)
    raw_materials = alert_rows(scoped_queryset(materials, scope), 'raw_material')
    return products.union(raw_materials, all=True).order_by('on_hand', 'name', 'warehouse_id', 'product_id')
