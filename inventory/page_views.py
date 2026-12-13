import re

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect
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
from .services.custom_fields import (
    ACCESS_ADMIN_CUSTOM_FIELDS, CHOICE_KINDS, VIEW_PRODUCT_CUSTOM_FIELDS, normalize_value, visible_definitions,
)
from .models import Product, ProductCustomField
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
        if self.mode != 'add' and Product.objects.filter(
            Q(product_type__uses_components=True) | Q(has_variants=True), pk=self.kwargs['pk'],
        ).exists():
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
            'product_variant_limit': settings.INVENTORY_VARIANT_LIMIT,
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


ADD_FIELD = (*VIEW_PRODUCT_CUSTOM_FIELDS, 'inventory.add_productcustomfield')
CHANGE_FIELD = (*VIEW_PRODUCT_CUSTOM_FIELDS, 'inventory.change_productcustomfield')
FIELD_KEY = re.compile(r'[a-z][a-z0-9_-]{0,39}\Z')


class ProductCustomFieldForm(forms.ModelForm):
    options_input = forms.CharField(
        label='Choices', required=False, max_length=6000, widget=forms.Textarea(attrs={'rows': 4}),
        help_text='For Select, Multi-select or Radio buttons, enter one key | Label per line. Example: steel | Steel.',
    )
    default_input = forms.CharField(
        label='Default value', required=False, max_length=2000,
        help_text='Use choice keys for Select and Radio, comma-separated keys for Multi-select, Yes or No for Yes / No, and YYYY-MM-DD for Date.',
        widget=forms.Textarea(attrs={'rows': 2}),
    )

    class Meta:
        model = ProductCustomField
        fields = (
            'label', 'key', 'kind', 'options_input', 'default_input', 'grid_span', 'required', 'admin_only', 'is_active',
        )
        labels = {'kind': 'Field type', 'is_active': 'Enabled', 'admin_only': 'Admin only'}
        help_texts = {
            'key': 'Use lowercase letters, digits, hyphens or underscores. The key and type stay fixed after creation.',
            'grid_span': 'Use 1 to 12 columns on wide screens. 6 gives a half-width field.',
            'admin_only': 'Only users with access to admin-only product custom fields can see or enter this value.',
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if not user.has_perm(ACCESS_ADMIN_CUSTOM_FIELDS):
            self.fields.pop('admin_only')
        for field in self.fields.values():
            if not isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'form-input'
        if self.instance.pk:
            self.fields['key'].disabled = self.fields['kind'].disabled = True
            self.initial['options_input'] = '\n'.join(
                '{} | {}'.format(option['key'], option['label']) for option in self.instance.options
            )
            value = self.instance.default_value
            if isinstance(value, list):
                value = ', '.join(value)
            elif isinstance(value, bool):
                value = 'Yes' if value else 'No'
            self.initial['default_input'] = value

    def clean_key(self):
        key = self.cleaned_data['key']
        if not FIELD_KEY.fullmatch(key):
            raise ValidationError('Start with a lowercase letter and use only lowercase letters, digits, hyphens or underscores.')
        return key

    def clean(self):
        data = super().clean()
        kind = data.get('kind')
        if not kind or 'options_input' not in data:
            return data
        raw_options = data['options_input']
        options = []
        if kind in CHOICE_KINDS:
            if not raw_options:
                self.add_error('options_input', 'Enter at least one choice.')
                return data
            keys = set()
            for line in raw_options.splitlines():
                if not line.strip():
                    continue
                key, separator, label = line.partition('|')
                key, label = key.strip(), label.strip()
                if not separator or not FIELD_KEY.fullmatch(key) or not label or len(label) > 120 or key in keys:
                    self.add_error('options_input', 'Each choice needs a unique lowercase key and a label of up to 120 characters.')
                    return data
                keys.add(key)
                options.append({'key': key, 'label': label})
            if {option['key'] for option in self.instance.options} - keys:
                self.add_error('options_input', 'Keep existing choice keys so saved product values remain readable.')
                return data
        elif raw_options:
            self.add_error('options_input', 'Choices apply to Select, Multi-select and Radio buttons.')
            return data

        default = data.get('default_input')
        if default:
            if kind == ProductCustomField.Kind.MULTI_SELECT:
                default = [key.strip() for key in default.split(',')]
            elif kind == ProductCustomField.Kind.CHECKBOX:
                default = {'yes': True, 'no': False}.get(default.lower(), default)
        try:
            self.instance.default_value = normalize_value(kind, options, default)
        except ValidationError as exc:
            self.add_error('default_input', exc)
        self.instance.options = options
        return data


class ProductCustomFieldListPage(ProtectedAccountPageView):
    template_name = 'inventory/custom_field_list.html'
    permission_required = VIEW_PRODUCT_CUSTOM_FIELDS
    extra_context = {'page_section': 'settings', 'page_label': 'Custom fields'}

    def get_context_data(self, **kwargs):
        user = self.request.user
        search = self.request.GET.get('q', '').strip()[:120]
        fields = visible_definitions(user, include_disabled=True).filter(
            Q(key__icontains=search) | Q(label__icontains=search)
        ).order_by('label', 'pk')
        return super().get_context_data(
            **kwargs, search=search, page=Paginator(fields, 20).get_page(self.request.GET.get('page')),
            can_add=user.has_perms(ADD_FIELD), can_change=user.has_perms(CHANGE_FIELD),
        )


class ProductCustomFieldFormPage(ProtectedAccountPageView):
    template_name = 'inventory/custom_field_form.html'
    editing = False

    def get_permission_required(self):
        return CHANGE_FIELD if self.editing else ADD_FIELD

    def show_form(self, form):
        return self.render_to_response(self.get_context_data(
            form=form, page_section='settings', page_label='Edit product custom field' if self.editing
            else 'Add product custom field',
        ))

    def get(self, request, **kwargs):
        fields = visible_definitions(request.user, include_disabled=True)
        instance = get_object_or_404(fields, pk=kwargs['pk']) if self.editing else None
        return self.show_form(ProductCustomFieldForm(instance=instance, user=request.user))

    @transaction.atomic
    def post(self, request, **kwargs):
        fields = visible_definitions(request.user, include_disabled=True)
        instance = None
        if self.editing:
            fields = fields.filter(pk=kwargs['pk'])
            fields.update(updated_at=F('updated_at'))
            instance = get_object_or_404(fields)
        form = ProductCustomFieldForm(request.POST, instance=instance, user=request.user)
        if form.is_valid():
            field = form.save(commit=False)
            actor = request.user.get_username()
            field.modified_by = actor
            if instance is None:
                field.create_by = actor
            try:
                with transaction.atomic():
                    field.save()
            except IntegrityError:
                form.add_error('key', 'Choose a unique field key and try again.')
            else:
                messages.success(request, 'Product custom field saved.')
                return redirect('common_pages:custom-fields')
        return self.show_form(form)
