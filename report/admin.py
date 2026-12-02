from django.contrib import admin

from common.admin import AuditedAdmin
from warehouse.admin import WarehouseScopedAdmin

from .models import CustomerGroup, CustomerGroupMembership, DailySalesObjective, ProductExpiryLot, StockThreshold


@admin.register(CustomerGroup)
class CustomerGroupAdmin(AuditedAdmin):
    search_fields = ['name']


@admin.register(CustomerGroupMembership)
class CustomerGroupMembershipAdmin(AuditedAdmin):
    list_display = ['customer', 'group']
    list_select_related = ['customer', 'group']
    search_fields = ['customer__name', 'group__name']


@admin.register(ProductExpiryLot)
class ProductExpiryLotAdmin(WarehouseScopedAdmin):
    warehouse_lookup = 'stock__warehouse_id'
    scoped_foreign_keys = {'stock': 'warehouse_id'}
    list_display = ['lot_number', 'stock', 'expiry_date', 'quantity']
    list_select_related = ['stock__product', 'stock__warehouse']
    search_fields = ['lot_number', 'stock__product__name', 'stock__product__sku']


@admin.register(StockThreshold)
class StockThresholdAdmin(WarehouseScopedAdmin):
    warehouse_lookup = 'stock__warehouse_id'
    scoped_foreign_keys = {'stock': 'warehouse_id'}
    list_display = ['stock', 'quantity']
    list_select_related = ['stock__product', 'stock__warehouse']
    search_fields = ['stock__product__name', 'stock__product__sku']


@admin.register(DailySalesObjective)
class DailySalesObjectiveAdmin(WarehouseScopedAdmin):
    list_display = ['warehouse', 'date', 'amount']
    list_select_related = ['warehouse']
    date_hierarchy = 'date'
