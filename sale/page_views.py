from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from rest_framework.exceptions import PermissionDenied as WarehousePermissionDenied

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from accounting.models import base_currency
from accounting.services import SALES_PAYMENT_VIEW, available_payment_accounts, sale_total_in_base_currency
from common.csv_files import MAX_PRODUCT_CSV_ROWS
from inventory.models import Brand, ProductCategory
from tax_management.services.trade import trade_tax_details
from warehouse.models import WareHouse
from warehouse.scope import WarehouseScopePageMixin, all_warehouse_access, lock_warehouse_scope, scoped_queryset, warehouse_scope

from .forms import AmountForm, CouponForm, ExpiryForm, GiftCardForm, PosSettingsForm
from .models import (
    Chalan, Courier, Delivery, DeliveryStatus, GiftCard, PackingSlip, PosSettings, PosTable, SalesQuotation,
    SalesOrder, SalesReturn, quotation_valid_until,
)
from .permissions import (
    ACTION_PERMISSIONS, CHALAN_CREATE, CHALAN_DELETE, CHALAN_EDIT, CHALAN_ITEM_VIEW, CHALAN_VIEW,
    COURIER_CREATE, COURIER_EDIT, COURIER_VIEW, DELIVERY_ASSIGN, DELIVERY_CHANGE, DELIVERY_VIEW,
    ITEM_VIEW, PACKING_SLIP_GENERATE, PACKING_SLIP_PRINT, PACKING_SLIP_VIEW, POS_PERMS, POS_SETTINGS_CHANGE,
    POS_SETTINGS_VIEW,
    QUOTE_ADD, QUOTE_DELETE, QUOTE_DETAIL, QUOTE_EDIT, QUOTE_VIEW,
    RETURN_CREATE, RETURN_EDIT, RETURN_VIEW, SALES_CREATE_PERMISSIONS, SALES_EDIT_PERMISSIONS, can_access_pos_settings,
)
from .services import (
    CARD_COLUMNS, COUPON_COLUMNS, REASSIGNABLE_STATUSES, STATUS_TRANSITIONS, Status,
    card_data, has_instrument_permission, render_gift_card_image, require_instrument_permission, scoped_returns,
)


# Sales orders


class SalesListPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = ('sale.view_salesorder',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_add = has_role_permissions(self.request.user, SALES_CREATE_PERMISSIONS)
        context.update({
            'page_section': 'sale', 'page_mode': 'list', 'page_label': 'Sales list',
            'section_label': 'Sales', 'resource': {'singular': 'sale', 'plural': 'sales'},
            'list_url': reverse('sale_pages:sale-list'),
            'add_url': reverse('sale_pages:create-sale'),
            'list_api_url': reverse('sale:sales-order-list-view'),
            'view_url_template': reverse('sale_pages:sale-detail', args=[0]),
            'can_add': can_add,
            'secondary_url': reverse('sale_pages:import-sale') if can_add else '',
            'secondary_label': 'Import CSV',
            'can_delete': has_role_permissions(self.request.user, ('sale.delete_salesorder', 'sale.delete_salesorderitem')),
            'list_description': 'Customer orders, dates and totals.',
            'columns': [
                {'key': key, 'label': label, 'type': kind}
                for key, label, kind in [
                    ('order_number', 'Order number', 'text'), ('customer_name', 'Customer', 'text'),
                    ('order_date', 'Order date', 'text'), ('expected_delivery_date', 'Expected date', 'text'),
                    ('status', 'Status', 'status'), ('grand_total', 'Total', 'price'),
                    ('is_completed', 'Completed', 'boolean'),
                    ('actions', 'Actions', 'edit'),
                ]
            ],
        })
        if has_role_permissions(self.request.user, SALES_EDIT_PERMISSIONS):
            context['edit_url_template'] = reverse('sale_pages:edit-sale', args=[0])
            context['edit_disabled_field'] = 'is_completed'
        if context['can_delete']:
            context['delete_url_template'] = reverse('sale:sales-order-detail', args=[0])
            context['delete_disabled_field'] = 'is_completed'
        if has_role_permissions(self.request.user, ('sale.change_salesorder',)):
            context['complete_api_url'] = reverse('sale:sales-order-complete')
        return context


class SalesDetailPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'sale/detail.html'
    permission_required = ('sale.view_salesorder',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'sale', 'page_mode': 'detail', 'page_label': 'Sales details',
            'list_url': reverse('sale_pages:sale-list'),
            'detail_api_url': reverse('sale:sales-order-detail', args=[self.kwargs['pk']]),
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
            'can_view_items': has_role_permissions(self.request.user, ('sale.view_salesorderitem',)),
        })
        if context['can_view_items']:
            context['items_api_url'] = (reverse('sale:sales-order-item-list-view')
                                        + f'?sales_order={self.kwargs["pk"]}')
        if has_role_permissions(self.request.user, ('inventory.view_product',)):
            context['product_url_template'] = reverse('inventory_pages:product-detail', args=[0])
        if has_role_permissions(self.request.user, SALES_EDIT_PERMISSIONS):
            context['edit_url'] = reverse('sale_pages:edit-sale', args=[self.kwargs['pk']])
        if has_role_permissions(self.request.user, RETURN_CREATE):
            context['return_url'] = f"{reverse('sale_pages:create-return')}?sales_order={self.kwargs['pk']}"
        if has_role_permissions(self.request.user, SALES_PAYMENT_VIEW):
            context['payments_url'] = reverse('sale_pages:sales-payment-list', args=[self.kwargs['pk']])
        if has_role_permissions(self.request.user, QUOTE_VIEW):
            scope = warehouse_scope(self.request.user)
            quotes = SalesQuotation.objects.filter(sales_order_id=self.kwargs['pk'])
            quotes = scoped_queryset(scoped_queryset(quotes, scope), scope, 'sales_order__warehouse_id')
            quotation_id = quotes.values_list('pk', flat=True).first()
            if quotation_id:
                context['quotation_url'] = reverse('sale_pages:quotation-detail', args=[quotation_id])
        context.update(trade_tax_details(self.request.user, SalesOrder.objects.all(), self.kwargs['pk'],
                                         source='sale', finalized='is_completed', can_view_items=context['can_view_items']))
        return context


class SalesCreatePageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'sale/create.html'
    permission_required = SALES_CREATE_PERMISSIONS

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'sale', 'page_mode': 'add', 'page_label': 'Create sale',
            'list_url': reverse('sale_pages:sale-list'),
            'create_api_url': reverse('sale:sales-order-list'),
            'options_api_url': reverse('sale:sale-options'),
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
        })
        return context


class SalesImportPageView(SalesCreatePageView):
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_label': 'Import sale', 'form_heading': 'Import sale', 'save_label': 'Import sale',
            'create_api_url': reverse('sale:sales-order-import'),
            'options_api_url': reverse('sale:sales-import-options'),
            'csv_import': True, 'max_csv_rows': f'{MAX_PRODUCT_CSV_ROWS:,}',
        })
        return context


class SalesEditPageView(SalesCreatePageView):
    permission_required = SALES_EDIT_PERMISSIONS

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs['pk']
        context.update({
            'page_mode': 'edit', 'page_label': 'Edit sale', 'form_heading': 'Edit sale',
            'form_method': 'PATCH', 'save_label': 'Save changes',
            'create_api_url': reverse('sale:sales-order-update', args=[pk]),
            'detail_api_url': reverse('sale:sales-order-detail', args=[pk]),
            'items_api_url': reverse('sale:sales-order-item-list-view') + f'?sales_order={pk}',
            'options_api_url': reverse('sale:sales-edit-options'),
        })
        return context


# Sales returns


class SalesReturnPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = RETURN_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_section='sale', sale_area='returns', section_label='Sales',
                       list_url=reverse('sale_pages:return-list'))
        return context

    def get_record(self):
        records = scoped_returns(SalesReturn.objects.all(), warehouse_scope(self.request.user))
        return get_object_or_404(records, pk=self.kwargs['pk'])


class SalesReturnListPageView(SalesReturnPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_delete = has_role_permissions(user, ('sale.delete_salesreturn', 'sale.delete_salesreturnitem'))
        context.update({
            'page_mode': 'list', 'page_label': 'Sales returns', 'resource': {'singular': 'sales return', 'plural': 'sales returns'},
            'list_description': 'Returns against completed sales.', 'list_api_url': reverse('sale:sales-return-list-view'),
            'add_url': reverse('sale_pages:create-return'), 'add_label': 'Create return',
            'can_add': has_role_permissions(user, RETURN_CREATE), 'can_delete': can_delete,
            'view_url_template': reverse('sale_pages:return-detail', args=[0]),
            'columns': [{'key': key, 'label': label, 'type': kind} for key, label, kind in (
                ('return_number', 'Return number', 'text'), ('sales_order_number', 'Sales order', 'text'),
                ('customer_name', 'Customer', 'text'), ('warehouse_name', 'Warehouse', 'text'),
                ('return_date', 'Return date', 'text'), ('is_completed', 'Completed', 'boolean'), ('actions', 'Actions', 'edit'),
            )],
        })
        if has_role_permissions(user, RETURN_EDIT):
            context.update(edit_url_template=reverse('sale_pages:edit-return', args=[0]), edit_disabled_field='is_completed')
        if can_delete:
            context.update(delete_url_template=reverse('sale:sales-return-detail', args=[0]), delete_disabled_field='is_completed')
        if has_role_permissions(user, ('sale.change_salesreturn',)):
            context.update(complete_api_url=reverse('sale:sales-return-complete'), complete_id_field='return_id',
                           complete_result_key='sales_return', complete_label='return')
        return context


class SalesReturnCreatePageView(SalesReturnPageView):
    template_name = 'sale/return_form.html'
    permission_required = RETURN_CREATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_mode='add', form_heading='Create sales return',
                       create_api_url=reverse('sale:sales-return-list'), options_api_url=reverse('sale:sales-return-options'),
                       selected_order=self.request.GET.get('sales_order', ''),
                       today=timezone.localdate().isoformat())
        return context


class SalesReturnEditPageView(SalesReturnCreatePageView):
    permission_required = RETURN_EDIT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.get_record().pk
        context.update(page_mode='edit', form_heading='Edit sales return', form_method='PATCH',
                       create_api_url=reverse('sale:sales-return-update', args=[pk]),
                       detail_api_url=reverse('sale:sales-return-detail', args=[pk]),
                       options_api_url=reverse('sale:sales-return-edit-options', args=[pk]))
        return context


class SalesReturnDetailPageView(SalesReturnPageView):
    template_name = 'sale/return_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        record = self.get_record()
        user = self.request.user
        context.update(page_mode='detail', detail_api_url=reverse('sale:sales-return-detail', args=[record.pk]),
                       can_view_items=has_role_permissions(user, ('sale.view_salesreturnitem',)))
        if has_role_permissions(user, ('sale.view_salesorder',)):
            context['order_url'] = reverse('sale_pages:sale-detail', args=[record.sales_order_id])
        if has_role_permissions(user, RETURN_EDIT):
            context['edit_url'] = reverse('sale_pages:edit-return', args=[record.pk])
        if has_role_permissions(user, ('sale.change_salesreturn',)):
            context['complete_api_url'] = reverse('sale:sales-return-complete')
            context['return_complete_label'] = 'Complete return'
        return context


# Sales quotations


class QuotationPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = QUOTE_VIEW

    def get_record(self):
        records = scoped_queryset(SalesQuotation.objects.all(), warehouse_scope(self.request.user))
        return get_object_or_404(records, pk=self.kwargs['pk'])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_section='sale', sale_area='quotations', section_label='Sales', quotation=True,
                       list_url=reverse('sale_pages:quotation-list'))
        return context


class QuotationListPageView(QuotationPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context.update(
            page_mode='list', page_label='Sales quotations', resource={'singular': 'quotation', 'plural': 'quotations'},
            list_description='Customer quotes, validity dates, and responses.',
            list_api_url=reverse('sale:quotation-list'), add_url=reverse('sale_pages:quotation-create'),
            view_url_template=reverse('sale_pages:quotation-detail', args=[0]),
            can_add=has_role_permissions(user, QUOTE_ADD), can_delete=has_role_permissions(user, QUOTE_DELETE),
            columns=[{'key': key, 'label': label, 'type': kind} for key, label, kind in (
                ('quotation_number', 'Quotation number', 'text'), ('customer_name', 'Customer', 'text'),
                ('order_date', 'Quotation date', 'text'), ('valid_until', 'Valid until', 'text'),
                ('status_name', 'Status', 'text'), ('grand_total', 'Total', 'price'), ('actions', 'Actions', 'edit'),
            )],
        )
        if has_role_permissions(user, QUOTE_EDIT):
            context.update(edit_url_template=reverse('sale_pages:quotation-edit', args=[0]), edit_disabled_field='is_locked')
        if context['can_delete']:
            context.update(delete_url_template=reverse('sale:quotation-detail', args=[0]), delete_disabled_field='is_locked')
        return context


class QuotationCreatePageView(QuotationPageView):
    template_name = 'sale/create.html'
    permission_required = (*QUOTE_VIEW, *QUOTE_ADD)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_mode='add', form_heading='Create quotation', save_label='Save draft',
                       create_api_url=reverse('sale:quotation-list'), options_api_url=reverse('sale:quotation-options'),
                       today=timezone.localdate(), valid_until=quotation_valid_until(),
                       base_currency=settings.INVENTORY_BASE_CURRENCY)
        return context


class QuotationEditPageView(QuotationCreatePageView):
    permission_required = QUOTE_EDIT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        record = self.get_record()
        endpoint = reverse('sale:quotation-detail', args=[record.pk])
        context.update(page_mode='edit', form_heading='Edit quotation', save_label='Save changes', form_method='PATCH',
                       create_api_url=endpoint, detail_api_url=endpoint,
                       options_api_url=reverse('sale:quotation-edit-options'))
        return context


class QuotationDetailPageView(QuotationPageView):
    template_name = 'sale/quotation_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        record = self.get_record()
        user = self.request.user
        context.update(
            page_mode='detail', detail_api_url=reverse('sale:quotation-detail', args=[record.pk]),
            can_view_items=has_role_permissions(user, ITEM_VIEW),
            actions=[{'key': key, 'label': label, 'url': reverse('sale:quotation-action', args=[record.pk, key])}
                     for key, label in (('issue', 'Issue quotation'), ('accept', 'Record acceptance'),
                         ('decline', 'Record decline'), ('revise', 'Revise quotation'), ('convert', 'Create sales order'))
                     if has_role_permissions(user, ACTION_PERMISSIONS[key])],
        )
        if record.status == Status.DRAFT and has_role_permissions(user, QUOTE_EDIT):
            context['edit_url'] = reverse('sale_pages:quotation-edit', args=[record.pk])
        if has_role_permissions(user, ACTION_PERMISSIONS['convert']):
            context['show_payment_account'] = True
            context['payment_accounts'] = available_payment_accounts(warehouse_scope(user)).filter(
                Q(warehouse_id=record.warehouse_id) | Q(warehouse_id__isnull=True),
            )
        if record.issued_at and has_role_permissions(user, QUOTE_DETAIL):
            context['pdf_url'] = reverse('report:quotation-pdf', args=[record.pk])
        return context


# Chalans & packing slips


class ChalanPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = CHALAN_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_section='sale', sale_area='chalans', section_label='Sales',
                       list_url=reverse('sale_pages:chalan-list'))
        return context

    def get_record(self):
        records = scoped_queryset(Chalan.objects.select_related('delivery'), warehouse_scope(self.request.user))
        return get_object_or_404(records, pk=self.kwargs['pk'])


class ChalanListPageView(ChalanPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context.update(
            page_mode='list', page_label='Chalan list', resource={'singular': 'Chalan', 'plural': 'Chalans'},
            hide_list_hint=True, list_description='Search by Chalan number, customer, or customer reference.',
            add_url=reverse('sale_pages:chalan-create'), add_label='Create Chalan',
            can_add=has_role_permissions(user, CHALAN_CREATE),
            list_api_url=reverse('sale:chalan-list-view'),
            view_url_template=reverse('sale_pages:chalan-detail', args=[0]),
            columns=[{'key': key, 'label': label, 'type': kind} for key, label, kind in (
                ('chalan_number', 'Chalan number', 'text'), ('customer_name', 'Customer', 'text'),
                ('warehouse_name', 'Warehouse', 'text'), ('chalan_date', 'Chalan date', 'text'),
                ('expected_delivery_date', 'Expected delivery', 'text'), ('grand_total', 'Total', 'price'),
                ('is_delivered', 'Delivered', 'boolean'), ('actions', 'Actions', 'edit'),
            )],
        )
        if has_role_permissions(user, CHALAN_EDIT):
            context.update(edit_url_template=reverse('sale_pages:chalan-edit', args=[0]), edit_disabled_field='is_delivered')
        if has_role_permissions(user, CHALAN_DELETE):
            context.update(can_delete=True, delete_url_template=reverse('sale:chalan-detail', args=[0]),
                           delete_disabled_field='is_delete_locked',
                           hard_delete_description='Its items, packing slip, and delivery history will also be removed.')
        return context


class ChalanCreatePageView(ChalanPageView):
    template_name = 'sale/chalan_form.html'
    permission_required = CHALAN_CREATE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_mode='add', page_label='Create Chalan', save_label='Create Chalan',
                       write_api_url=reverse('sale:chalan-list'), options_api_url=reverse('sale:chalan-options'))
        return context


class ChalanEditPageView(ChalanCreatePageView):
    permission_required = CHALAN_EDIT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.get_record().pk
        context.update(page_mode='edit', page_label='Edit Chalan', save_label='Save changes',
                       write_api_url=reverse('sale:chalan-update', args=[pk]),
                       detail_api_url=reverse('sale:chalan-detail', args=[pk]),
                       options_api_url=reverse('sale:chalan-edit-options'))
        return context


class ChalanDetailPageView(ChalanPageView):
    template_name = 'sale/chalan_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        chalan = self.get_record()
        pk = chalan.pk
        context.update(page_mode='detail', page_label='Chalan details',
                       detail_api_url=reverse('sale:chalan-detail', args=[pk]),
                       is_delivered=chalan.is_delivered,
                       can_view_items=has_role_permissions(self.request.user, CHALAN_ITEM_VIEW))
        if not chalan.is_delivered and has_role_permissions(self.request.user, CHALAN_EDIT):
            context['edit_url'] = reverse('sale_pages:chalan-edit', args=[pk])
        if has_role_permissions(self.request.user, PACKING_SLIP_VIEW):
            slip = PackingSlip.objects.filter(chalan_id=pk).only('slip_number').first()
            if slip:
                context['packing_slip_number'] = slip.slip_number
                if has_role_permissions(self.request.user, PACKING_SLIP_PRINT):
                    context['packing_slip_report'] = {'detail_url': reverse('report:packing-slip-pdf', args=[slip.pk])}
            elif has_role_permissions(self.request.user, PACKING_SLIP_GENERATE):
                context['packing_slip_generate_url'] = reverse('sale:packing-slip-generate', args=[pk])
        if has_role_permissions(self.request.user, DELIVERY_VIEW):
            delivery = getattr(chalan, 'delivery', None)
            if delivery:
                context.update(delivery_url=reverse('sale_pages:delivery-detail', args=[delivery.pk]),
                               delivery_status=delivery.get_status_display())
            elif has_role_permissions(self.request.user, DELIVERY_ASSIGN):
                context['assign_courier_url'] = reverse('sale_pages:delivery-assign', args=[pk])
        context.update(trade_tax_details(self.request.user, Chalan.objects.all(), pk, source='chalan',
                                         finalized='is_delivered', can_view_items=context['can_view_items']))
        return context


class PackingSlipListPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = PACKING_SLIP_VIEW
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            page_section='sale', sale_area='packing-slips', section_label='Sales', page_mode='list',
            page_label='Packing slip list', list_heading='Packing slip list',
            resource={'singular': 'packing slip', 'plural': 'packing slips'}, hide_list_hint=True,
            list_description='Search by slip number, Chalan number, or customer.',
            list_api_url=reverse('sale:packing-slip-list'),
            view_url_template=reverse('sale_pages:chalan-detail', args=[0]),
            columns=[
                {'key': 'slip_number', 'label': 'Packing slip number', 'type': 'text'},
                {'key': 'chalan_number', 'label': 'Chalan number', 'type': 'text'},
                {'key': 'customer_name', 'label': 'Customer', 'type': 'text'},
                {'key': 'warehouse_name', 'label': 'Warehouse', 'type': 'text'},
                {'key': 'created_at', 'label': 'Generated at', 'type': 'datetime'},
                {'key': 'actions', 'label': 'Actions', 'view_label': 'View Chalan', 'view_id_field': 'chalan'},
            ],
        )
        return context


# Couriers & deliveries


class CourierPageView(ProtectedAccountPageView):
    permission_required = COURIER_VIEW

    def has_permission(self):
        return has_role_permissions(self.request.user, self.get_permission_required())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_section='sale', sale_area='couriers', section_label='Sales',
                       resource={'singular': 'courier', 'plural': 'couriers'},
                       list_url=reverse('sale_pages:courier-list'), hide_catalog_hint=True, hide_list_hint=True)
        return context


class CourierListPageView(CourierPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context.update(page_mode='list', page_label='Couriers', list_api_url=reverse('sale:courier-list'),
                       add_url=reverse('sale_pages:courier-create'), add_label='Create courier',
                       can_add=has_role_permissions(user, COURIER_CREATE),
                       list_description='Search by courier name, contact, phone, or email.',
                       columns=[{'key': key, 'label': label, 'type': kind} for key, label, kind in (
                           ('name', 'Courier', 'text'), ('contact_person', 'Contact person', 'text'),
                           ('phone', 'Phone', 'text'), ('email', 'Email', 'text'), ('is_active', 'Status', 'status'),
                       )])
        if has_role_permissions(user, COURIER_EDIT):
            context['edit_url_template'] = reverse('sale_pages:courier-edit', args=[0])
            context['columns'].append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
        return context


class CourierCreatePageView(CourierPageView):
    permission_required = COURIER_CREATE
    template_name = 'inventory/add.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_mode='add', page_label='Create courier', form_heading='Create courier',
                       save_label='Create courier', fields_template='sale/includes/courier_fields.html',
                       create_api_url=reverse('sale:courier-list'))
        return context


class CourierEditPageView(CourierCreatePageView):
    permission_required = COURIER_EDIT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        courier = get_object_or_404(Courier.objects.only('pk'), pk=self.kwargs['pk'])
        api_url = reverse('sale:courier-detail', args=[courier.pk])
        context.update(page_mode='edit', page_label='Edit courier', form_heading='Edit courier',
                       save_label='Save changes', form_method='PATCH', create_api_url=api_url, detail_api_url=api_url)
        return context


class DeliveryPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = DELIVERY_VIEW

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_section='sale', sale_area='deliveries', section_label='Sales',
                       list_url=reverse('sale_pages:delivery-list'))
        return context


class DeliveryListPageView(DeliveryPageView):
    template_name = 'sale/delivery_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            page_mode='list', page_label='Deliveries', resource={'singular': 'delivery', 'plural': 'deliveries'},
            hide_list_hint=True, list_description='Search by Chalan, customer, courier, or tracking number.',
            list_api_url=reverse('sale:delivery-list'),
            view_url_template=reverse('sale_pages:delivery-detail', args=[0]), delivery_statuses=DeliveryStatus.choices,
            columns=[{'key': key, 'label': label, 'type': kind} for key, label, kind in (
                ('chalan_number', 'Chalan number', 'text'), ('customer_name', 'Customer', 'text'),
                ('warehouse_name', 'Warehouse', 'text'), ('courier_name', 'Courier', 'text'),
                ('tracking_number', 'Tracking number', 'text'), ('status_label', 'Status', 'text'),
                ('updated_at', 'Updated at', 'datetime'), ('actions', 'Actions', 'edit'),
            )],
        )
        if has_role_permissions(self.request.user, COURIER_VIEW):
            context.update(secondary_url=reverse('sale_pages:courier-list'), secondary_label='Couriers')
        return context


class DeliveryAssignmentPageView(DeliveryPageView):
    permission_required = DELIVERY_ASSIGN
    template_name = 'sale/delivery_assign.html'

    def get(self, request, *args, **kwargs):
        chalans = Chalan.objects.select_related('customer', 'warehouse', 'delivery')
        self.chalan = get_object_or_404(scoped_queryset(chalans, warehouse_scope(request.user)), pk=kwargs['pk'])
        delivery = getattr(self.chalan, 'delivery', None)
        if delivery:
            return redirect('sale_pages:delivery-detail', pk=delivery.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(page_mode='add', page_label='Assign courier', chalan=self.chalan,
                       assignment_url=reverse('sale:delivery-assign', args=[self.chalan.pk]),
                       delivery_url_template=reverse('sale_pages:delivery-detail', args=[0]),
                       couriers=Courier.objects.filter(is_active=True))
        if has_role_permissions(self.request.user, COURIER_CREATE):
            context['create_courier_url'] = reverse('sale_pages:courier-create')
        return context


class DeliveryDetailPageView(DeliveryPageView):
    template_name = 'sale/delivery_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        scope = warehouse_scope(user)
        records = Delivery.objects.select_related('chalan__customer', 'chalan__warehouse', 'chalan__packing_slip',
                                                  'chalan__delivery_payment__account', 'courier')
        delivery = get_object_or_404(scoped_queryset(records, scope, 'chalan__warehouse_id'), pk=self.kwargs['pk'])
        slip = getattr(delivery.chalan, 'packing_slip', None)
        context.update(page_mode='detail', page_label='Delivery details', delivery=delivery,
                       status_updates=delivery.status_updates.all(),
                       payment=getattr(delivery.chalan, 'delivery_payment', None))
        if slip and has_role_permissions(user, PACKING_SLIP_VIEW):
            context['packing_slip_number'] = slip.slip_number
            if has_role_permissions(user, PACKING_SLIP_PRINT):
                context['packing_slip_report'] = {'detail_url': reverse('report:packing-slip-pdf', args=[slip.pk])}
        if has_role_permissions(user, DELIVERY_CHANGE):
            context['update_url'] = reverse('sale:delivery-detail', args=[delivery.pk])
            if delivery.status in REASSIGNABLE_STATUSES:
                context['couriers'] = Courier.objects.filter(Q(is_active=True) | Q(pk=delivery.courier_id))
            options = STATUS_TRANSITIONS.get(delivery.status, ())
            if DeliveryStatus.HANDED_OVER in options and (slip is None or not delivery.courier.is_active):
                context['needs_packing_slip'] = slip is None
                context['needs_active_courier'] = not delivery.courier.is_active
                options = tuple(option for option in options if option != DeliveryStatus.HANDED_OVER)
            if options:
                context.update(status_url=reverse('sale:delivery-status', args=[delivery.pk]), status_options=options)
            if DeliveryStatus.DELIVERED in options:
                amount = sale_total_in_base_currency(delivery.chalan)
                if amount > 0:
                    accounts = available_payment_accounts(scope).filter(
                        Q(warehouse_id=delivery.chalan.warehouse_id) | Q(warehouse__isnull=True),
                    ).order_by('name', 'pk')
                    context.update(delivery_payment_due=amount, payment_currency=base_currency(), receiving_accounts=accounts)
        return context


# Point of sale & instruments


class POSSettingsPage(ProtectedAccountPageView):
    template_name = 'sale/pos_settings.html'
    extra_context = {'page_section': 'settings', 'page_label': 'POS settings'}

    def has_permission(self):
        permissions = POS_SETTINGS_CHANGE if self.request.method == 'POST' else POS_SETTINGS_VIEW
        return can_access_pos_settings(self.request.user, permissions)

    def get(self, request, **kwargs):
        can_change = has_role_permissions(request.user, POS_SETTINGS_CHANGE)
        form = PosSettingsForm(instance=PosSettings.objects.filter(pk=1).first(), can_change=can_change)
        return self.render_to_response(self.get_context_data(form=form, can_change=can_change))

    @transaction.atomic
    def post(self, request, **kwargs):
        try:
            scope = lock_warehouse_scope(request.user)
        except WarehousePermissionDenied as exc:
            raise PermissionDenied from exc
        if not all_warehouse_access(scope) or not has_role_permissions(request.user, POS_SETTINGS_CHANGE):
            raise PermissionDenied

        form = PosSettingsForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form, can_change=True))

        actor = request.user.get_username()
        records = PosSettings.objects.filter(pk=1)
        records.update(updated_at=F('updated_at'))
        changes = {**form.cleaned_data, 'modified_by': actor}
        records.update_or_create(pk=1, defaults=changes, create_defaults={**changes, 'create_by': actor})
        messages.success(request, 'POS settings saved.')
        return redirect('common_pages:pos-settings')


class POSPage(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = POS_PERMS
    template_name = 'sale/pos.html'
    extra_context = {'page_section': 'sale', 'sale_area': 'pos', 'page_label': 'Point of sale'}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        scope = warehouse_scope(self.request.user)
        defaults = PosSettings.objects.filter(pk=1).first() or PosSettings()
        ctx.update(warehouses=scoped_queryset(WareHouse.objects.filter(is_active=True), scope, 'pk'),
                   default_warehouse_id=defaults.default_warehouse_id, featured_only=defaults.featured_only,
                   table_management=defaults.table_management,
                   pos_tables=scoped_queryset(PosTable.objects.filter(is_active=True, warehouse__is_active=True), scope)
                   if defaults.table_management else (),
                   accounts=available_payment_accounts(scope), categories=ProductCategory.objects.filter(is_active=True),
                   brands=Brand.objects.filter(is_active=True), currency=settings.INVENTORY_BASE_CURRENCY,
                   today=timezone.localdate(), can_add_customer=self.request.user.has_perm('people.add_party'))
        return ctx


class InstrumentPage(ProtectedAccountPageView):
    template_name = 'sale/instruments.html'
    is_card = True

    def has_permission(self):
        return has_instrument_permission(self.request.user, 'view', self.is_card)

    def get_context_data(self, **kwargs):
        user = self.request.user
        title = 'Gift cards' if self.is_card else 'Coupons'
        form = GiftCardForm if self.is_card else CouponForm
        return super().get_context_data(
            **kwargs, is_card=self.is_card, title=title, page_label=title, page_section='sale',
            sale_area='gift-cards' if self.is_card else 'coupons', currency=settings.INVENTORY_BASE_CURRENCY,
            columns=(CARD_COLUMNS if self.is_card else COUPON_COLUMNS).items(),
            form=form() if has_instrument_permission(user, 'add', self.is_card) else None,
            can_change=has_instrument_permission(user, 'change', self.is_card))


class GiftCardDetailPage(ProtectedAccountPageView):
    template_name = 'sale/gift_card.html'

    def has_permission(self):
        return has_instrument_permission(self.request.user, 'view', True)

    def get_context_data(self, **kwargs):
        card = get_object_or_404(GiftCard, pk=kwargs['pk'])
        return super().get_context_data(
            **kwargs, card=card, row=card_data(card), page_label='Gift card', page_section='sale', sale_area='gift-cards',
            entries=card.entries.select_related('created_by').order_by('-pk'), currency=settings.INVENTORY_BASE_CURRENCY,
            can_change=has_instrument_permission(self.request.user, 'change', True), recharge=AmountForm(),
            expiry=ExpiryForm(initial={'expired_date': card.expired_date}))


@login_required
@never_cache
@require_safe
def card_image(request, pk):
    require_instrument_permission(request.user, 'view', True)
    card = get_object_or_404(GiftCard, pk=pk)
    mode = 'attachment' if 'download' in request.GET else 'inline'
    return HttpResponse(render_gift_card_image(card), content_type='image/png', headers={
        'Content-Disposition': f'{mode}; filename="gift-card-{card.card_no[-4:]}.png"'})
