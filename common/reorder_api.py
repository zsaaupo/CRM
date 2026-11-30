from collections.abc import Mapping
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.permissions import has_role_permissions
from inventory.models import Product
from raw_material.models import RawMaterial
from warehouse.models import WareHouse
from warehouse.scope import (
    WarehouseScopeAPIMixin, check_warehouse, lock_warehouse_scope, scoped_queryset, warehouse_scope,
)

from .models import ProductReorderLevel
from .reorder import alert_rows
from .views import BaseAPIMixin, BasePagination


PRODUCT_ALERT_PERMISSIONS = ('inventory.view_product', 'warehouse.view_stock')
PRODUCT_REORDER_ADD_PERMISSIONS = (*PRODUCT_ALERT_PERMISSIONS, 'inventory.add_product')
PRODUCT_REORDER_EDIT_PERMISSIONS = (*PRODUCT_ALERT_PERMISSIONS, 'inventory.change_product')
RAW_MATERIAL_ALERT_PERMISSIONS = ('raw_material.view_rawmaterial',)


class ReorderLevelSerializer(serializers.Serializer):
    reorder_level = serializers.DecimalField(max_digits=18, decimal_places=6,
                                             min_value=Decimal('0'), allow_null=True)


def parse_product_reorder_levels(raw_levels, user):
    if raw_levels in (None, [], ''):
        return []
    if not isinstance(raw_levels, list):
        raise serializers.ValidationError({'reorder_levels': ['Enter reorder levels as a list.']})
    if not has_role_permissions(user, PRODUCT_REORDER_ADD_PERMISSIONS):
        raise PermissionDenied('You do not have permission to set product reorder levels.')
    scope = warehouse_scope(user)

    entries = []
    seen = set()
    errors = {}
    for index, item in enumerate(raw_levels):
        if not isinstance(item, Mapping):
            raise serializers.ValidationError({'reorder_levels': ['Each reorder level entry must be an object.']})
        raw_warehouse = item.get('warehouse')
        if isinstance(raw_warehouse, bool) or not (
            isinstance(raw_warehouse, int) or (isinstance(raw_warehouse, str) and raw_warehouse.isdigit())
        ):
            raise serializers.ValidationError({'reorder_levels': [f'Entry {index + 1}: choose a valid warehouse.']})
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
        raise serializers.ValidationError({'reorder_levels': errors})
    return entries


def save_product_reorder_levels(product, entries, user):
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
        raise serializers.ValidationError({'reorder_levels': missing})
    ProductReorderLevel.objects.bulk_create([
        ProductReorderLevel(product=product, warehouse=warehouses[warehouse_id], reorder_level=level)
        for warehouse_id, level in entries
    ])


@method_decorator(never_cache, name='dispatch')
class ProductReorderLevelAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = {
        'GET': PRODUCT_ALERT_PERMISSIONS,
        'PUT': PRODUCT_REORDER_EDIT_PERMISSIONS,
    }
    http_method_names = ['get', 'head', 'options', 'put']

    def get_levels(self, pk, warehouse_id, scope):
        warehouse = get_object_or_404(WareHouse.objects.filter(is_active=True), pk=warehouse_id)
        check_warehouse(scope, warehouse.pk, hide=True)
        product = get_object_or_404(Product.objects.regular_products(), pk=pk)
        return product.reorder_levels.filter(warehouse=warehouse)

    def get(self, request, pk, warehouse_id):
        levels = self.get_levels(pk, warehouse_id, request.warehouse_scope)
        level = levels.values_list('reorder_level', flat=True).first()
        return Response(ReorderLevelSerializer({'reorder_level': level}).data)

    @transaction.atomic
    def put(self, request, pk, warehouse_id):
        scope = lock_warehouse_scope(request.user)
        self.check_permissions(request)
        levels = self.get_levels(pk, warehouse_id, scope)
        serializer = ReorderLevelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        level = serializer.validated_data['reorder_level']
        if level is None:
            levels.delete()
        else:
            levels.update_or_create(product_id=pk, warehouse_id=warehouse_id, defaults={'reorder_level': level})
        return Response(ReorderLevelSerializer(serializer.validated_data).data)


class ReorderAlertSerializer(serializers.Serializer):
    item_type = serializers.CharField()
    product_id = serializers.IntegerField()
    warehouse_id = serializers.IntegerField()
    name = serializers.CharField()
    sku = serializers.CharField()
    warehouse_name = serializers.CharField()
    unit_code = serializers.CharField()
    quantity = serializers.DecimalField(source='on_hand', max_digits=18, decimal_places=6)
    reorder_level = serializers.DecimalField(max_digits=18, decimal_places=6)
    detail_url = serializers.SerializerMethodField()

    def get_detail_url(self, row):
        route = ('raw_material_pages:material-detail' if row['item_type'] == 'raw_material'
                 else 'inventory_pages:product-detail')
        return reverse(route, args=[row['product_id']])


@method_decorator(never_cache, name='dispatch')
class ReorderAlertListAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ReorderAlertSerializer
    pagination_class = BasePagination
    http_method_names = ['get', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        scope = self.request.warehouse_scope
        product_levels = ProductReorderLevel.objects.filter(product__in=Product.objects.regular_products())
        materials = RawMaterial.objects.all()
        if not has_role_permissions(user, PRODUCT_ALERT_PERMISSIONS):
            product_levels = product_levels.none()
        if not has_role_permissions(user, RAW_MATERIAL_ALERT_PERMISSIONS):
            materials = materials.none()

        products = alert_rows(scoped_queryset(product_levels, scope), 'product', require_stock=True)
        raw_materials = alert_rows(scoped_queryset(materials, scope), 'raw_material')
        return products.union(raw_materials, all=True).order_by('on_hand', 'name', 'warehouse_id', 'product_id')
