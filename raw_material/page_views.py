from django.conf import settings
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from purchase.permissions import RAW_MATERIAL_PURCHASE_PERMISSIONS
from warehouse.scope import WarehouseScopePageMixin, all_warehouse_access, scoped_queryset, warehouse_scope

from .models import RawMaterial
from .permissions import (
    BOM_CREATE, BOM_DELETE, BOM_EDIT, BOM_VIEW,
    PRODUCTION_COMPLETE, PRODUCTION_CREATE, PRODUCTION_DELETE, PRODUCTION_EDIT, PRODUCTION_VIEW,
)


RAW_MATERIAL_CREATE_PERMISSIONS = ('raw_material.view_rawmaterial', 'raw_material.add_rawmaterial')
RAW_MATERIAL_EDIT_PERMISSIONS = ('raw_material.view_rawmaterial', 'raw_material.change_rawmaterial')


class RawMaterialListPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = ('raw_material.view_rawmaterial',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_change = has_role_permissions(user, RAW_MATERIAL_EDIT_PERMISSIONS)
        can_delete = has_role_permissions(user, ('raw_material.delete_rawmaterial',))
        columns = [
            {'key': key, 'label': label, 'type': kind}
            for key, label, kind in (
                ('name', 'Material', 'identity'), ('sku', 'SKU', 'text'), ('warehouse_name', 'Warehouse', 'text'),
                ('unit_code', 'Unit', 'text'), ('quantity', 'On hand', 'text'),
                ('reorder_level', 'Reorder level', 'text'), ('low_stock', 'Low stock', 'boolean'),
                ('status', 'Status', 'status'), ('actions', 'Actions', 'edit'),
            )
        ]
        context.update({
            'resource': {'singular': 'raw material', 'plural': 'raw materials'},
            'page_section': 'raw_material', 'section_label': 'Raw Material', 'page_mode': 'list',
            'page_label': 'Raw material list',
            'list_url': reverse('raw_material_pages:material-list'),
            'add_url': reverse('raw_material_pages:add-material'),
            'list_api_url': reverse('raw_material:material-list-view'),
            'view_url_template': reverse('raw_material_pages:material-detail', args=[0]),
            'can_add': has_role_permissions(user, RAW_MATERIAL_CREATE_PERMISSIONS),
            'can_delete': can_delete,
            'columns': columns,
            'hide_list_hint': True,
        })
        if can_change:
            context['edit_url_template'] = reverse('raw_material_pages:edit-material', args=[0])
        if can_delete:
            context['delete_url_template'] = reverse('raw_material:material-detail', args=[0])
        return context


class RawMaterialDetailPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'raw_material/material_detail.html'
    permission_required = ('raw_material.view_rawmaterial',)

    def get_context_data(self, **kwargs):
        user = self.request.user
        records = scoped_queryset(RawMaterial.objects.all(), warehouse_scope(user))
        record = get_object_or_404(records, pk=self.kwargs['pk'])
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'raw_material', 'page_mode': 'detail', 'page_label': 'Raw material details',
            'list_url': reverse('raw_material_pages:material-list'),
            'detail_api_url': reverse('raw_material:material-detail', args=[record.pk]),
        })
        if has_role_permissions(user, RAW_MATERIAL_EDIT_PERMISSIONS):
            context['edit_url'] = reverse('raw_material_pages:edit-material', args=[record.pk])
        return context


class RawMaterialCreatePageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'inventory/add.html'
    permission_required = RAW_MATERIAL_CREATE_PERMISSIONS

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = warehouse_scope(self.request.user)
        warehouse_locked = not all_warehouse_access(scope)
        context.update({
            'page_section': 'raw_material', 'section_label': 'Raw Material', 'page_mode': 'add',
            'resource': {'singular': 'raw material', 'plural': 'raw materials'},
            'page_label': 'Add raw material', 'form_heading': 'Add raw material', 'save_label': 'Add raw material',
            'list_url': reverse('raw_material_pages:material-list'),
            'fields_template': 'raw_material/fields.html', 'hide_catalog_hint': True,
            'create_api_url': reverse('raw_material:material-list'),
            'options_api_url': reverse('raw_material:material-options'),
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
            'warehouse_locked': warehouse_locked,
            'warehouse_default': scope.warehouse_id if warehouse_locked else '',
        })
        return context


class RawMaterialEditPageView(RawMaterialCreatePageView):
    permission_required = RAW_MATERIAL_EDIT_PERMISSIONS

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = warehouse_scope(self.request.user)
        record = get_object_or_404(scoped_queryset(RawMaterial.objects.all(), scope), pk=self.kwargs['pk'])
        context.update({
            'page_mode': 'edit', 'page_label': 'Edit raw material', 'form_heading': 'Edit raw material',
            'save_label': 'Save changes', 'form_method': 'PATCH',
            'create_api_url': reverse('raw_material:material-update', args=[record.pk]),
            'detail_api_url': reverse('raw_material:material-detail', args=[record.pk]),
            'options_api_url': reverse('raw_material:material-edit-options', args=[record.pk]),
            'warehouse_default': record.warehouse_id,
        })
        if not context['warehouse_locked']:
            context['warehouse_hint'] = 'Use a warehouse transfer to move existing stock.'
        return context


class BOMListPageView(ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = BOM_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_add = has_role_permissions(self.request.user, BOM_CREATE)
        can_edit = has_role_permissions(self.request.user, BOM_EDIT)
        can_delete = has_role_permissions(self.request.user, BOM_DELETE)
        context.update({
            'page_section': 'raw_material', 'raw_material_area': 'boms', 'page_mode': 'list',
            'page_label': 'Bills of Materials', 'section_label': 'Raw materials',
            'list_heading': 'Bills of Materials',
            'resource': {'singular': 'BOM', 'plural': 'BOMs'},
            'list_url': reverse('raw_material_pages:bom-list'),
            'add_url': reverse('raw_material_pages:create-bom'),
            'add_label': 'Add BOM',
            'list_api_url': reverse('raw_material:bom-list-view'),
            'view_url_template': reverse('raw_material_pages:bom-detail', args=[0]),
            'can_add': can_add,
            'can_delete': can_delete,
            'list_description': 'Product recipes, base output quantities, and raw material requirements.',
            'columns': [
                {'key': key, 'label': label, 'type': kind}
                for key, label, kind in [
                    ('bom_code', 'BOM code', 'text'),
                    ('name', 'Name', 'text'),
                    ('finished_product_sku', 'Finished SKU', 'text'),
                    ('finished_product_name', 'Finished product', 'text'),
                    ('base_output_qty', 'Base output', 'text'),
                    ('is_active', 'Active', 'boolean'),
                    ('actions', 'Actions', 'edit'),
                ]
            ],
        })
        if can_edit:
            context['edit_url_template'] = reverse('raw_material_pages:edit-bom', args=[0])
        if can_delete:
            context['delete_url_template'] = reverse('raw_material:bom-detail', args=[0])
        return context


class BOMCreatePageView(ProtectedAccountPageView):
    template_name = 'raw_material/bom_form.html'
    permission_required = BOM_CREATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'raw_material', 'raw_material_area': 'boms', 'page_mode': 'add',
            'page_label': 'Create BOM', 'form_heading': 'Create Bill of Materials', 'save_label': 'Save BOM',
            'list_url': reverse('raw_material_pages:bom-list'),
            'create_api_url': reverse('raw_material:bom-list'),
            'options_api_url': reverse('raw_material:bom-options'),
        })
        return context


class BOMEditPageView(BOMCreatePageView):
    permission_required = BOM_EDIT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_mode': 'edit', 'page_label': 'Edit BOM', 'form_heading': 'Edit Bill of Materials',
            'save_label': 'Save changes', 'form_method': 'PATCH',
            'create_api_url': reverse('raw_material:bom-update', args=[pk]),
            'detail_api_url': reverse('raw_material:bom-detail', args=[pk]),
            'items_api_url': reverse('raw_material:bom-component-list-view') + f'?bom={pk}',
            'options_api_url': reverse('raw_material:bom-edit-options'),
        })
        return context


class BOMDetailPageView(ProtectedAccountPageView):
    template_name = 'raw_material/bom_detail.html'
    permission_required = BOM_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_section': 'raw_material', 'raw_material_area': 'boms', 'page_mode': 'detail',
            'page_label': 'BOM details',
            'list_url': reverse('raw_material_pages:bom-list'),
            'detail_api_url': reverse('raw_material:bom-detail', args=[pk]),
            'can_view_components': has_role_permissions(self.request.user, ('raw_material.view_bomcomponent',)),
            'items_api_url': reverse('raw_material:bom-component-list-view') + f'?bom={pk}',
        })
        if has_role_permissions(self.request.user, BOM_EDIT):
            context['edit_url'] = reverse('raw_material_pages:edit-bom', args=[pk])
        if has_role_permissions(self.request.user, PRODUCTION_CREATE):
            context['produce_url'] = f"{reverse('raw_material_pages:create-production')}?bom={pk}"
        return context


class ProductionOrderListPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = PRODUCTION_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_add = has_role_permissions(self.request.user, PRODUCTION_CREATE)
        can_edit = has_role_permissions(self.request.user, PRODUCTION_EDIT)
        can_delete = has_role_permissions(self.request.user, PRODUCTION_DELETE)
        context.update({
            'page_section': 'raw_material', 'raw_material_area': 'production', 'page_mode': 'list',
            'page_label': 'Production orders', 'section_label': 'Raw materials',
            'list_heading': 'Production orders',
            'resource': {'singular': 'production order', 'plural': 'production orders'},
            'list_url': reverse('raw_material_pages:production-list'),
            'add_url': reverse('raw_material_pages:create-production'),
            'add_label': 'Create production order',
            'list_api_url': reverse('raw_material:production-list-view'),
            'view_url_template': reverse('raw_material_pages:production-detail', args=[0]),
            'can_add': can_add,
            'can_delete': can_delete,
            'list_description': 'Planned batches, material requirements, and finished goods completions.',
            'columns': [
                {'key': key, 'label': label, 'type': kind}
                for key, label, kind in [
                    ('order_number', 'Order number', 'text'),
                    ('finished_product_sku', 'Finished SKU', 'text'),
                    ('finished_product_name', 'Finished product', 'text'),
                    ('warehouse_name', 'Warehouse', 'text'),
                    ('planned_qty', 'Planned qty', 'text'),
                    ('actual_good_qty', 'Produced qty', 'text'),
                    ('order_date', 'Order date', 'text'),
                    ('is_completed', 'Completed', 'boolean'),
                    ('actions', 'Actions', 'edit'),
                ]
            ],
        })
        if can_edit:
            context['edit_url_template'] = reverse('raw_material_pages:edit-production', args=[0])
            context['edit_disabled_field'] = 'is_completed'
        if can_delete:
            context['delete_url_template'] = reverse('raw_material:production-detail', args=[0])
            context['delete_disabled_field'] = 'is_completed'
        if has_role_permissions(self.request.user, PRODUCTION_COMPLETE):
            context['complete_api_url'] = reverse('raw_material:production-complete')
            context['complete_id_field'] = 'production_order_id'
            context['complete_result_key'] = 'production_order'
            context['complete_label'] = 'production order'
        return context


class ProductionOrderCreatePageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'raw_material/production_form.html'
    permission_required = PRODUCTION_CREATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'raw_material', 'raw_material_area': 'production', 'page_mode': 'add',
            'page_label': 'Create production order', 'form_heading': 'Create production order',
            'save_label': 'Create production order',
            'list_url': reverse('raw_material_pages:production-list'),
            'create_api_url': reverse('raw_material:production-list'),
            'options_api_url': reverse('raw_material:production-options'),
            'preview_api_url': reverse('raw_material:bom-preview'),
            'can_purchase_material': has_role_permissions(self.request.user, RAW_MATERIAL_PURCHASE_PERMISSIONS),
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
            'today': timezone.localdate(),
        })
        return context


class ProductionOrderEditPageView(ProductionOrderCreatePageView):
    permission_required = PRODUCTION_EDIT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_mode': 'edit', 'page_label': 'Edit production order',
            'form_heading': 'Edit production order', 'save_label': 'Save changes',
            'form_method': 'PATCH',
            'create_api_url': reverse('raw_material:production-update', args=[pk]),
            'detail_api_url': reverse('raw_material:production-detail', args=[pk]),
            'items_api_url': reverse('raw_material:production-line-list-view') + f'?production_order={pk}',
            'options_api_url': reverse('raw_material:production-edit-options'),
        })
        return context


class ProductionOrderDetailPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'raw_material/production_detail.html'
    permission_required = PRODUCTION_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_section': 'raw_material', 'raw_material_area': 'production', 'page_mode': 'detail',
            'page_label': 'Production order details',
            'list_url': reverse('raw_material_pages:production-list'),
            'detail_api_url': reverse('raw_material:production-detail', args=[pk]),
            'can_view_items': has_role_permissions(self.request.user, ('raw_material.view_productionmaterialline',)),
            'can_complete': has_role_permissions(self.request.user, PRODUCTION_COMPLETE),
            'complete_api_url': reverse('raw_material:production-complete'),
        })
        if context['can_view_items']:
            context['items_api_url'] = reverse('raw_material:production-line-list-view') + f'?production_order={pk}'
        if has_role_permissions(self.request.user, PRODUCTION_EDIT):
            context['edit_url'] = reverse('raw_material_pages:edit-production', args=[pk])
        if has_role_permissions(self.request.user, ('inventory.view_product',)):
            context['product_url_template'] = reverse('inventory_pages:product-detail', args=[0])
        if has_role_permissions(self.request.user, ('raw_material.view_rawmaterial',)):
            context['raw_material_url_template'] = reverse('raw_material_pages:material-detail', args=[0])
        return context
