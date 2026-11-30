from django.contrib import admin

from common.admin import AuditedAdmin
from warehouse.admin import WarehouseScopedAdmin

from .models import BillOfMaterials, BOMComponent, ProductionMaterialLine, ProductionOrder


class BOMComponentInline(admin.TabularInline):
    model = BOMComponent
    extra = 0
    autocomplete_fields = ['raw_material', 'unit']


@admin.register(BillOfMaterials)
class BillOfMaterialsAdmin(AuditedAdmin):
    list_display = ['bom_code', 'name', 'finished_product', 'base_output_qty', 'is_active', 'created_at']
    list_filter = ['is_active']
    search_fields = ['bom_code', 'name', 'finished_product__name', 'finished_product__sku']
    autocomplete_fields = ['finished_product']
    inlines = [BOMComponentInline]


@admin.register(BOMComponent)
class BOMComponentAdmin(AuditedAdmin):
    list_display = ['bom', 'line_number', 'raw_material', 'unit', 'qty_per_base_output', 'wastage_percent', 'quantity_basis']
    list_filter = ['quantity_basis']
    search_fields = ['bom__bom_code', 'raw_material__name', 'raw_material__sku']
    autocomplete_fields = ['bom', 'raw_material', 'unit']


@admin.register(ProductionOrder)
class ProductionOrderAdmin(WarehouseScopedAdmin):
    posted_lookup = 'is_completed'
    list_display = ['order_number', 'finished_product', 'warehouse', 'planned_qty', 'actual_good_qty', 'is_completed', 'order_date']
    list_filter = ['is_completed', 'warehouse']
    search_fields = ['order_number', 'bom__bom_code', 'finished_product__name', 'finished_product__sku']
    autocomplete_fields = ['warehouse', 'bom', 'finished_product']
    list_select_related = ['warehouse', 'bom', 'finished_product']


@admin.register(ProductionMaterialLine)
class ProductionMaterialLineAdmin(WarehouseScopedAdmin):
    warehouse_lookup = 'production_order__warehouse_id'
    scoped_foreign_keys = {'production_order': 'warehouse_id'}
    posted_lookup = 'production_order__is_completed'
    list_display = ['production_order', 'line_number', 'raw_material', 'unit', 'planned_qty', 'actual_qty']
    search_fields = ['production_order__order_number', 'raw_material__name', 'raw_material__sku']
    autocomplete_fields = ['production_order', 'raw_material', 'unit']
    list_select_related = ['production_order', 'raw_material', 'unit']
