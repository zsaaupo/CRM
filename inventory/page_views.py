from django.core.exceptions import ImproperlyConfigured
from django.conf import settings
from django.urls import reverse
from django.utils.safestring import mark_safe
from rest_framework.exceptions import PermissionDenied

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from common.services.reorder import (
    PRODUCT_ALERT_PERMISSIONS, PRODUCT_REORDER_ADD_PERMISSIONS, PRODUCT_REORDER_EDIT_PERMISSIONS,
)
from warehouse.models import WareHouse
from warehouse.scope import scoped_queryset, warehouse_scope
from .services.barcodes import CUSTOM_DIMENSIONS, LABEL_FIELDS, MAX_LABELS, PRESETS
from .catalog import RESOURCE_MAP
from .custom_fields import visible_definitions
from .models import Product
from .product_descriptions import render_description


class InventoryPageView(ProtectedAccountPageView):
    resource_key = None
    mode = 'list'

    @property
    def resource(self):
        if self.resource_key not in RESOURCE_MAP:
            raise ImproperlyConfigured('Declare a registered inventory resource.')
        return RESOURCE_MAP[self.resource_key]

    def get_permission_required(self):
        permissions = [self.resource.permission('view')]
        if self.mode == 'add':
            permissions.append(self.resource.permission('add'))
        elif self.mode == 'edit':
            permissions.append(self.resource.permission('change'))
        return permissions

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        resource = self.resource
        context.update({
            'resource': resource,
            'page_section': 'inventory',
            'inventory_key': resource.key,
            'inventory_mode': self.mode,
            'page_mode': self.mode,
            'page_label': f'Add {resource.singular}' if self.mode == 'add' else f'{resource.singular.capitalize()} list',
            'list_url': reverse(f'inventory_pages:{resource.key}-list'),
            'add_url': reverse(f'inventory_pages:add-{resource.key}'),
            'list_api_url': reverse(f'inventory:{resource.key}-list-view'),
            'create_api_url': reverse(f'inventory:{resource.key}-list'),
            'can_add': self.request.user.has_perm(resource.permission('add')),
            'can_delete': self.request.user.has_perm(resource.permission('delete')),
            'columns': [{'key': key, 'label': label, 'type': kind} for key, label, kind in resource.columns],
        })
        can_change = self.request.user.has_perm(resource.permission('change'))
        if resource.key == 'product' or can_change or context['can_delete']:
            context['columns'].append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
        if resource.key == 'product':
            context['view_url_template'] = reverse('inventory_pages:product-detail', args=[0])
        if can_change:
            context['edit_url_template'] = reverse(f'inventory_pages:edit-{resource.key}', args=[0])
        if context['can_delete']:
            context['delete_url_template'] = reverse(f'inventory:{resource.key}-detail', args=[0])
        if resource.key == 'currency':
            for column in context['columns']:
                if column['key'] == 'exchange_rate':
                    column['label'] = f'Rate ({settings.INVENTORY_BASE_CURRENCY} per unit)'
        return context


class InventoryListPageView(InventoryPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.resource_key == 'product':
            context.update({
                'secondary_url': reverse('inventory_pages:print-barcodes'),
                'secondary_label': 'Print barcodes',
            })
        return context


class ProductReorderLevelsMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        required = PRODUCT_REORDER_ADD_PERMISSIONS if self.mode == 'add' else PRODUCT_ALERT_PERMISSIONS
        if self.resource_key != 'product' or not has_role_permissions(user, required):
            return context
        if self.mode != 'add' and Product.objects.filter(pk=self.kwargs['pk'], product_type__uses_components=True).exists():
            return context
        try:
            scope = warehouse_scope(user)
        except PermissionDenied:
            return context

        context['product_reorder_warehouses'] = scoped_queryset(
            WareHouse.objects.filter(is_active=True).order_by('name', 'pk'), scope, 'pk',
        )
        if self.mode != 'add':
            context.update({
                'product_reorder_pk': self.kwargs['pk'],
                'can_change_product_reorder_level': has_role_permissions(user, PRODUCT_REORDER_EDIT_PERMISSIONS),
            })
        return context


class ProductDetailPageView(ProductReorderLevelsMixin, InventoryPageView):
    template_name = 'inventory/product_detail.html'
    resource_key = 'product'
    mode = 'detail'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        description = (Product.objects.regular_products().filter(pk=self.kwargs['pk'])
                       .values_list('description', 'description_html').first())
        context.update({
            'page_label': 'Product details',
            'detail_api_url': reverse('inventory:product-detail', args=[self.kwargs['pk']]),
            'product_description_html': mark_safe(render_description(*description)) if description else '',
        })
        if self.request.user.has_perm('inventory.change_product'):
            context['edit_url'] = reverse('inventory_pages:edit-product', args=[self.kwargs['pk']])
        return context


class InventoryAddPageView(ProductReorderLevelsMixin, InventoryPageView):
    template_name = 'inventory/add.html'
    mode = 'add'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'fields_template': f'inventory/fields/{self.resource.key}.html',
            'is_product': self.resource_key == 'product',
            'form_heading': f'Add {self.resource.singular}',
            'save_label': f'Add {self.resource.singular}',
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
            'options_api_url': (
                reverse('inventory:product-options') if self.resource_key == 'product'
                else reverse('inventory:unit-options') if self.resource_key == 'unit'
                else ''
            ),
        })
        if self.resource_key == 'product':
            fields = list(visible_definitions(self.request.user))
            context['product_custom_fields'] = fields
            context['tinymce_license_key'] = settings.TINYMCE_LICENSE_KEY
            if self.mode == 'add':
                context['product_custom_defaults'] = {
                    field.key: field.default_value for field in fields if field.default_value is not None
                }
        return context


class InventoryEditPageView(InventoryAddPageView):
    mode = 'edit'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_label': f'Edit {self.resource.singular}', 'form_heading': f'Edit {self.resource.singular}',
            'save_label': 'Save changes', 'form_method': 'PATCH',
            'create_api_url': reverse(f'inventory:{self.resource.key}-update', args=[self.kwargs['pk']]),
            'detail_api_url': reverse(f'inventory:{self.resource.key}-detail', args=[self.kwargs['pk']]),
            'editing_currency': self.resource_key == 'currency',
            'lock_code': self.resource_key in ('product-type', 'status', 'currency'),
        })
        if self.resource_key == 'product':
            context['options_api_url'] = reverse('inventory:product-edit-options', args=[self.kwargs['pk']])
        elif self.resource_key == 'unit':
            context['options_api_url'] = reverse('inventory:unit-edit-options', args=[self.kwargs['pk']])
        return context


# ==============================================================================
# Barcode Printing Page (merged from barcode_views.py)
# ==============================================================================

class PrintBarcodesPageView(ProtectedAccountPageView):
    template_name = 'inventory/print_barcodes.html'
    permission_required = ('inventory.view_product',)

    def get_context_data(self, **kwargs):
        return {
            **super().get_context_data(**kwargs),
            'page_section': 'inventory',
            'inventory_mode': 'print-barcodes',
            'page_label': 'Print barcodes',
            'presets': [(key, name) for key, (name, _) in PRESETS.items()],
            'label_fields': LABEL_FIELDS,
            'custom_dimensions': CUSTOM_DIMENSIONS,
            'max_labels': MAX_LABELS,
            'search_url': reverse('inventory:barcode-search'),
            'print_url': reverse('inventory:print-barcodes'),
        }
