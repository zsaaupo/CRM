from django.urls import reverse
from django.utils import timezone

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from warehouse.scope import WarehouseScopePageMixin

from .permissions import (
    BOM_CREATE, BOM_DELETE, BOM_EDIT, BOM_VIEW,
    PRODUCTION_COMPLETE, PRODUCTION_CREATE, PRODUCTION_DELETE, PRODUCTION_EDIT, PRODUCTION_VIEW,
)


class BOMListPageView(ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = BOM_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_add = has_role_permissions(self.request.user, BOM_CREATE)
        can_edit = has_role_permissions(self.request.user, BOM_EDIT)
        can_delete = has_role_permissions(self.request.user, BOM_DELETE)
        context.update({
            'page_section': 'manufacturing', 'manufacturing_area': 'boms', 'page_mode': 'list',
            'page_label': 'Bills of Materials', 'section_label': 'Manufacturing',
            'list_heading': 'Bills of Materials',
            'resource': {'singular': 'BOM', 'plural': 'BOMs'},
            'list_url': reverse('manufacturing_pages:bom-list'),
            'add_url': reverse('manufacturing_pages:create-bom'),
            'add_label': 'Add BOM',
            'list_api_url': reverse('manufacturing:bom-list-view'),
            'view_url_template': reverse('manufacturing_pages:bom-detail', args=[0]),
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
            context['edit_url_template'] = reverse('manufacturing_pages:edit-bom', args=[0])
        if can_delete:
            context['delete_url_template'] = reverse('manufacturing:bom-detail', args=[0])
        return context


class BOMCreatePageView(ProtectedAccountPageView):
    template_name = 'manufacturing/bom_form.html'
    permission_required = BOM_CREATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'manufacturing', 'manufacturing_area': 'boms', 'page_mode': 'add',
            'page_label': 'Create BOM', 'form_heading': 'Create Bill of Materials', 'save_label': 'Save BOM',
            'list_url': reverse('manufacturing_pages:bom-list'),
            'create_api_url': reverse('manufacturing:bom-list'),
            'options_api_url': reverse('manufacturing:bom-options'),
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
            'create_api_url': reverse('manufacturing:bom-update', args=[pk]),
            'detail_api_url': reverse('manufacturing:bom-detail', args=[pk]),
            'items_api_url': reverse('manufacturing:bom-component-list-view') + f'?bom={pk}',
            'options_api_url': reverse('manufacturing:bom-edit-options'),
        })
        return context


class BOMDetailPageView(ProtectedAccountPageView):
    template_name = 'manufacturing/bom_detail.html'
    permission_required = BOM_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_section': 'manufacturing', 'manufacturing_area': 'boms', 'page_mode': 'detail',
            'page_label': 'BOM details',
            'list_url': reverse('manufacturing_pages:bom-list'),
            'detail_api_url': reverse('manufacturing:bom-detail', args=[pk]),
            'can_view_components': has_role_permissions(self.request.user, ('manufacturing.view_bomcomponent',)),
            'items_api_url': reverse('manufacturing:bom-component-list-view') + f'?bom={pk}',
        })
        if has_role_permissions(self.request.user, BOM_EDIT):
            context['edit_url'] = reverse('manufacturing_pages:edit-bom', args=[pk])
        if has_role_permissions(self.request.user, PRODUCTION_CREATE):
            context['produce_url'] = f"{reverse('manufacturing_pages:create-production')}?bom={pk}"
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
            'page_section': 'manufacturing', 'manufacturing_area': 'production', 'page_mode': 'list',
            'page_label': 'Production orders', 'section_label': 'Manufacturing',
            'list_heading': 'Production orders',
            'resource': {'singular': 'production order', 'plural': 'production orders'},
            'list_url': reverse('manufacturing_pages:production-list'),
            'add_url': reverse('manufacturing_pages:create-production'),
            'add_label': 'Create production order',
            'list_api_url': reverse('manufacturing:production-list-view'),
            'view_url_template': reverse('manufacturing_pages:production-detail', args=[0]),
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
            context['edit_url_template'] = reverse('manufacturing_pages:edit-production', args=[0])
            context['edit_disabled_field'] = 'is_completed'
        if can_delete:
            context['delete_url_template'] = reverse('manufacturing:production-detail', args=[0])
            context['delete_disabled_field'] = 'is_completed'
        if has_role_permissions(self.request.user, PRODUCTION_COMPLETE):
            context['complete_api_url'] = reverse('manufacturing:production-complete')
            context['complete_id_field'] = 'production_order_id'
            context['complete_result_key'] = 'production_order'
            context['complete_label'] = 'production order'
        return context


class ProductionOrderCreatePageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'manufacturing/production_form.html'
    permission_required = PRODUCTION_CREATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'manufacturing', 'manufacturing_area': 'production', 'page_mode': 'add',
            'page_label': 'Create production order', 'form_heading': 'Create production order',
            'save_label': 'Create production order',
            'list_url': reverse('manufacturing_pages:production-list'),
            'create_api_url': reverse('manufacturing:production-list'),
            'options_api_url': reverse('manufacturing:production-options'),
            'preview_api_url': reverse('manufacturing:bom-preview'),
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
            'create_api_url': reverse('manufacturing:production-update', args=[pk]),
            'detail_api_url': reverse('manufacturing:production-detail', args=[pk]),
            'items_api_url': reverse('manufacturing:production-line-list-view') + f'?production_order={pk}',
            'options_api_url': reverse('manufacturing:production-edit-options'),
        })
        return context


class ProductionOrderDetailPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'manufacturing/production_detail.html'
    permission_required = PRODUCTION_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_section': 'manufacturing', 'manufacturing_area': 'production', 'page_mode': 'detail',
            'page_label': 'Production order details',
            'list_url': reverse('manufacturing_pages:production-list'),
            'detail_api_url': reverse('manufacturing:production-detail', args=[pk]),
            'can_view_items': has_role_permissions(self.request.user, ('manufacturing.view_productionmaterialline',)),
            'can_complete': has_role_permissions(self.request.user, PRODUCTION_COMPLETE),
            'complete_api_url': reverse('manufacturing:production-complete'),
        })
        if context['can_view_items']:
            context['items_api_url'] = reverse('manufacturing:production-line-list-view') + f'?production_order={pk}'
        if has_role_permissions(self.request.user, PRODUCTION_EDIT):
            context['edit_url'] = reverse('manufacturing_pages:edit-production', args=[pk])
        if has_role_permissions(self.request.user, ('inventory.view_product',)):
            context['product_url_template'] = reverse('inventory_pages:product-detail', args=[0])
        if has_role_permissions(self.request.user, ('raw_material.view_rawmaterial',)):
            context['raw_material_url_template'] = reverse('raw_material_pages:material-detail', args=[0])
        return context
