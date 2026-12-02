import re

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect

from account.page_views import ProtectedAccountPageView

from .custom_fields import (
    ACCESS_ADMIN_CUSTOM_FIELDS, CHOICE_KINDS, VIEW_PRODUCT_CUSTOM_FIELDS, normalize_value, visible_definitions,
)
from .models import ProductCustomField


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
