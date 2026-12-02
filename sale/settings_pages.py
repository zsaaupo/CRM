from dataclasses import dataclass

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied as ScopeDenied

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from inventory.models import Product
from people.models import Party
from warehouse.models import WareHouse
from warehouse.scope import has_warehouse_scope, lock_warehouse_scope, scoped_queryset, warehouse_scope

from .models import Discount, DiscountPlan, PosTable, RewardAward, RewardPolicy
from .permissions import can_access_pos_settings


WEEKDAYS = tuple(enumerate(('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')))
REWARD_VIEW = ('sale.view_rewardpolicy',)
REWARD_CHANGE = (*REWARD_VIEW, 'sale.change_rewardpolicy')


class SettingsForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if not isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs['class'] = 'form-input'


class DiscountPlanForm(SettingsForm):
    class Meta:
        model = DiscountPlan
        fields = ('name', 'customers', 'is_active')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['customers'].queryset = Party.objects.filter(is_customer=True, is_active=True)


class DiscountForm(SettingsForm):
    weekdays = forms.TypedMultipleChoiceField(choices=WEEKDAYS, coerce=int, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = Discount
        fields = ('name', 'plans', 'all_products', 'products', 'kind', 'value', 'starts_on', 'ends_on',
                  'weekdays', 'minimum_quantity', 'maximum_quantity', 'is_active')
        widgets = {name: forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}) for name in ('starts_on', 'ends_on')}
        help_texts = {
            'value': 'Flat amounts are in the base currency and apply once per eligible line.',
            'products': 'Select products when All products is off.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['products'].queryset = Product.objects.regular_products()
        if not self.instance.pk:
            self.initial.update(starts_on=timezone.localdate(), weekdays=list(range(7)))

    def clean(self):
        data = super().clean()
        if data.get('is_active') and not (data.get('plans') is not None and data['plans'].filter(is_active=True).exists()):
            self.add_error('plans', 'Choose at least one active discount plan.')
        if data.get('all_products'):
            data['products'] = self.fields['products'].queryset.none()
        elif not data.get('products'):
            self.add_error('products', 'Choose at least one product.')
        if data.get('kind') == Discount.Kind.PERCENT and data.get('value') is not None and data['value'] > 100:
            self.add_error('value', 'Enter a percentage between 0 and 100.')
        if data.get('starts_on') and data.get('ends_on') and data['ends_on'] < data['starts_on']:
            self.add_error('ends_on', 'The end date must be on or after the start date.')
        if data.get('minimum_quantity') is not None and data.get('maximum_quantity') is not None:
            if data['maximum_quantity'] < data['minimum_quantity']:
                self.add_error('maximum_quantity', 'The maximum must be at least the minimum quantity.')
        return data


class PosTableForm(SettingsForm):
    class Meta:
        model = PosTable
        fields = ('warehouse', 'name', 'capacity', 'description', 'is_active')
        widgets = {'description': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        warehouses = WareHouse.objects.filter(is_active=True)
        if self.instance.pk:
            warehouses = WareHouse.objects.filter(pk=self.instance.warehouse_id)
            self.fields['warehouse'].disabled = True
        self.fields['warehouse'].queryset = scoped_queryset(warehouses, scope, 'pk').order_by('name', 'pk')


class RewardPolicyForm(SettingsForm):
    class Meta:
        model = RewardPolicy
        fields = ('is_active', 'amount_per_point', 'minimum_sale_amount', 'expiry_months')
        labels = {'is_active': 'Enable reward points', 'expiry_months': 'Expires after (months)'}


@dataclass(frozen=True)
class Setting:
    model: type
    form: type
    title: str
    singular: str
    description: str

    def permissions(self, action=None):
        name = self.model._meta.model_name
        return (f'sale.view_{name}', f'sale.{action}_{name}') if action else (f'sale.view_{name}',)


SALES_SETTINGS = {
    'discount-plans': Setting(DiscountPlan, DiscountPlanForm, 'Discount plans', 'discount plan',
                              'Choose the customers eligible for a discount.'),
    'discounts': Setting(Discount, DiscountForm, 'Discounts', 'discount',
                         'Apply the largest eligible promotion per line after manual line discounts and before tax.'),
    'pos-tables': Setting(PosTable, PosTableForm, 'Tables', 'table',
                          'Manage tables by warehouse. Enable table selection in POS settings.'),
}


def scoped_table_access(user, permissions=SALES_SETTINGS['pos-tables'].permissions()):
    return has_role_permissions(user, permissions) and has_warehouse_scope(user)


class SalesSettingsPage(ProtectedAccountPageView):
    resource = ''
    mode = 'list'

    @property
    def setting(self):
        return SALES_SETTINGS[self.resource]

    def get_permission_required(self):
        return self.setting.permissions({'add': 'add', 'edit': 'change'}.get(self.mode))

    def has_permission(self):
        if self.resource == 'pos-tables':
            return scoped_table_access(self.request.user, self.get_permission_required())
        return super().has_permission()

    def get_context_data(self, **kwargs):
        resource, setting = self.resource, self.setting
        return super().get_context_data(
            **kwargs, page_section='settings', page_label=setting.title, description=setting.description,
            resource=resource, singular=setting.singular, list_url=reverse(f'common_pages:{resource}'),
            edit_route=f'common_pages:{resource}-edit',
            add_url=reverse(f'common_pages:{resource}-add') if self.allowed('add') else '',
            can_change=self.allowed('change'),
        )

    def allowed(self, action):
        grants = self.setting.permissions(action)
        return (has_role_permissions(self.request.user, grants) if self.resource == 'pos-tables'
                else self.request.user.has_perms(grants))

    def records(self, scope):
        rows = self.setting.model.objects.all()
        if self.resource == 'pos-tables':
            return scoped_queryset(rows, scope).select_related('warehouse')
        if self.resource == 'discount-plans':
            return rows.prefetch_related('customers')
        return rows.prefetch_related('plans')

    def form(self, instance=None, data=None, scope=None):
        options = {'scope': scope} if self.resource == 'pos-tables' else {}
        return self.setting.form(data, instance=instance, **options)

    def get(self, request, **kwargs):
        scope = warehouse_scope(request.user) if self.resource == 'pos-tables' else None
        records = self.records(scope)
        if self.mode == 'list':
            search = request.GET.get('q', '').strip()[:150]
            page = Paginator(records.filter(name__icontains=search), 20).get_page(request.GET.get('page'))
            return self.render_to_response(self.get_context_data(page=page, search=search))
        instance = get_object_or_404(records, pk=kwargs['pk']) if self.mode == 'edit' else None
        return self.render_to_response(self.get_context_data(form=self.form(instance, scope=scope), instance=instance))

    @transaction.atomic
    def post(self, request, **kwargs):
        if self.mode == 'list':
            return self.http_method_not_allowed(request, **kwargs)
        try:
            scope = lock_warehouse_scope(request.user) if self.resource == 'pos-tables' else None
        except ScopeDenied as exc:
            raise PermissionDenied from exc
        if not self.allowed('change' if self.mode == 'edit' else 'add'):
            raise PermissionDenied
        instance = None
        if self.mode == 'edit':
            rows = self.records(scope).filter(pk=kwargs['pk'])
            rows.update(updated_at=F('updated_at'))
            instance = get_object_or_404(rows)
        form = self.form(instance, request.POST, scope)
        if form.is_valid():
            try:
                with transaction.atomic():
                    record = form.save(commit=False)
                    record.modified_by = request.user.get_username()
                    if instance is None:
                        record.create_by = record.modified_by
                    record.save()
                    form.save_m2m()
            except IntegrityError:
                form.add_error(None, 'This record could not be saved. Review the name and related records.')
            else:
                messages.success(request, 'Settings saved.')
                return redirect(f'common_pages:{self.resource}')
        return self.render_to_response(self.get_context_data(form=form, instance=instance))

    def get_template_names(self):
        return ['sale/settings_list.html' if self.mode == 'list' else 'sale/settings_form.html']


class RewardSettingsPage(ProtectedAccountPageView):
    template_name = 'sale/reward_settings.html'
    extra_context = {'page_section': 'settings', 'page_label': 'Reward points'}

    def has_permission(self):
        permissions = REWARD_CHANGE if self.request.method == 'POST' else REWARD_VIEW
        return can_access_pos_settings(self.request.user, permissions)

    def show(self, form):
        user = self.request.user
        awards = RewardAward.objects.none()
        if has_role_permissions(user, ('sale.view_rewardaward', 'sale.view_salesorder')):
            awards = RewardAward.objects.select_related('sale__customer').annotate(
                reversed_points=Sum('reversals__points', default=0),
                remaining_points=F('points') - Sum('reversals__points', default=0),
            ).order_by('-created_at', '-pk')[:20]
        return self.render_to_response(self.get_context_data(
            form=form, can_change=has_role_permissions(user, REWARD_CHANGE), awards=awards,
            currency=settings.INVENTORY_BASE_CURRENCY, today=timezone.localdate(),
        ))

    def get(self, request, **kwargs):
        form = RewardPolicyForm(instance=RewardPolicy.objects.filter(pk=1).first())
        if not has_role_permissions(request.user, REWARD_CHANGE):
            for field in form.fields.values():
                field.disabled = True
        return self.show(form)

    @transaction.atomic
    def post(self, request, **kwargs):
        form = RewardPolicyForm(request.POST)
        if not form.is_valid():
            return self.show(form)
        RewardPolicy.objects.filter(pk=1).update(updated_at=F('updated_at'))
        actor = request.user.get_username()
        fields = {**form.cleaned_data, 'modified_by': actor}
        RewardPolicy.objects.update_or_create(pk=1, defaults=fields, create_defaults={**fields, 'create_by': actor})
        messages.success(request, 'Reward settings saved.')
        return redirect('common_pages:reward-points')
