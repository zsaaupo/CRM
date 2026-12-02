import json

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import APIException, ValidationError

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from report.rendering import ReportUnavailable

from .models import StockAdjustment, StockCount, WareHouse
from .scope import WarehouseScopePageMixin, all_warehouse_access, has_warehouse_scope, scoped_queryset, warehouse_scope
from .serializers import StockCountCreateSerializer, StockCountFinalizeSerializer
from .services import (
    ADD_COUNT, COUNT_ORDERING, DRAFT_COUNT_ADJUSTMENT, FINALIZE_COUNT, MAX_TRANSFER_CSV_ROWS, VIEW_COUNT,
    available_reports, count_options, count_page, create_finalized_count_adjustment, create_stock_count,
    decimal_text, export_stock_counts, finalize_stock_count, match_counts, summarize_count,
)


LIST_COLUMNS = (
    ('created_at', 'Date'), ('reference_no', 'Reference'), ('warehouse', 'Warehouse'),
    ('category', 'Category'), ('brand', 'Brand'), ('count_type', 'Type'),
    ('initial_file', 'Initial file'), ('final_file', 'Final file'), ('actions', 'Actions'),
)


def form_errors(detail, path=()):
    if isinstance(detail, dict):
        return [error for key, value in detail.items() for error in form_errors(value, (*path, key))]
    if isinstance(detail, (list, tuple)):
        indexed = any(isinstance(value, dict) for value in detail)
        return [error for number, value in enumerate(detail, start=1)
                for error in form_errors(value, (*path, f'Row {number}') if indexed else path)]
    label = ' / '.join(str(part).replace('_', ' ') for part in path if part not in ('non_field_errors', 'items'))
    return [f'{label.capitalize()}: {detail}' if label else str(detail)]


# Warehouse activity reports


class WarehouseReportPageView(ProtectedAccountPageView):
    template_name = 'warehouse/report.html'

    def has_permission(self):
        return has_warehouse_scope(self.request.user) and bool(available_reports(warehouse_scope(self.request.user)))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = warehouse_scope(self.request.user)
        reports = {}
        for key, (label, _, columns) in available_reports(scope).items():
            reports[key] = {
                'label': label, 'url': reverse(f'warehouse:report-{key}', args=[0]),
                'columns': [dict(key=col[0], label=col[1], type=col[2] if len(col) > 2 else 'text') for col in columns],
            }
        context.update(page_section='warehouses', page_mode='report', page_label='Warehouse report', reports=reports,
                       warehouses=scoped_queryset(WareHouse.objects.order_by('name', 'pk'), scope, 'pk'),
                       choose_warehouse=all_warehouse_access(scope))
        return context


# Warehouses & stock


class WareHousePageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    mode = 'list'

    def get_permission_required(self):
        permissions = ['warehouse.view_warehouse']
        if self.mode == 'add':
            permissions.append('warehouse.add_warehouse')
        elif self.mode == 'edit':
            permissions.append('warehouse.change_warehouse')
        return permissions

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        columns = [
            {'key': key, 'label': label, 'type': kind}
            for key, label, kind in [
                ('name', 'Name', 'text'), ('code', 'Code', 'text'),
                ('address', 'Address', 'text'), ('phone', 'Phone', 'text'),
                ('email', 'Email', 'text'), ('is_active', 'Status', 'status'),
            ]
        ]
        can_change = has_role_permissions(user, ('warehouse.change_warehouse',))
        can_delete = has_role_permissions(user, ('warehouse.delete_warehouse',))
        if can_change or can_delete:
            columns.append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
        heading = 'Warehouse list' if self.mode == 'list' else f'{self.mode.capitalize()} warehouse'
        context.update({
            'resource': {'singular': 'warehouse', 'plural': 'warehouses'},
            'page_section': 'warehouses', 'section_label': 'Warehouses',
            'page_mode': self.mode, 'page_label': heading, 'form_heading': heading,
            'save_label': 'Save changes' if self.mode == 'edit' else 'Add warehouse',
            'list_url': reverse('warehouse_pages:warehouse-list'),
            'add_url': reverse('warehouse_pages:add-warehouse'),
            'list_api_url': reverse('warehouse:warehouse-list-view'),
            'create_api_url': reverse('warehouse:warehouse-list'),
            'fields_template': 'warehouse/fields.html',
            'can_add': has_role_permissions(user, ('warehouse.add_warehouse',)) and all_warehouse_access(warehouse_scope(user)),
            'can_delete': can_delete, 'columns': columns,
        })
        if can_change:
            context['edit_url_template'] = reverse('warehouse_pages:edit-warehouse', args=[0])
        if can_delete:
            context['delete_url_template'] = reverse('warehouse:warehouse-detail', args=[0])
        if self.mode == 'edit':
            context.update({
                'form_method': 'PATCH',
                'create_api_url': reverse('warehouse:warehouse-update', args=[self.kwargs['pk']]),
                'detail_api_url': reverse('warehouse:warehouse-detail', args=[self.kwargs['pk']]),
            })
        return context


class WareHouseListPageView(WareHousePageView):
    template_name = 'warehouse/list.html'


class WareHouseAddPageView(WareHousePageView):
    requires_all_warehouses = True
    template_name = 'warehouse/add.html'
    mode = 'add'


class WareHouseEditPageView(WareHousePageView):
    template_name = 'warehouse/add.html'
    mode = 'edit'


class StockListPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = ('warehouse.view_stock',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'warehouses', 'page_mode': 'stock-list', 'page_label': 'Stock list',
            'section_label': 'Warehouses', 'resource': {'singular': 'stock', 'plural': 'stock'},
            'list_api_url': reverse('warehouse:stock-list'),
            'view_url_template': reverse('warehouse_pages:stock-detail', args=[0]),
            'list_description': 'Current quantities by warehouse and product.',
            'columns': [{'key': key, 'label': label, 'type': kind} for key, label, kind in [
                ('warehouse_name', 'Warehouse', 'text'), ('product_sku', 'SKU', 'text'),
                ('product_name', 'Product', 'text'), ('quantity', 'Current quantity', 'text'),
                ('unit_code', 'Unit', 'text'), ('actions', 'Actions', 'edit'),
            ]],
        })
        return context


class StockChartPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'warehouse/stock_chart.html'
    permission_required = ('warehouse.view_stock',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scope = warehouse_scope(self.request.user)
        context.update({
            'page_section': 'warehouses', 'page_mode': 'stock-chart',
            'page_label': 'Stock chart', 'section_label': 'Warehouses',
            'chart_api_url': reverse('warehouse:stock-chart'),
            'choose_warehouse': all_warehouse_access(scope),
            'warehouses': scoped_queryset(WareHouse.objects.order_by('name', 'pk'), scope, 'pk'),
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
        })
        return context


class StockDetailPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'warehouse/stock_detail.html'
    permission_required = ('warehouse.view_stock',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'warehouses', 'page_mode': 'stock-detail', 'page_label': 'Stock details',
            'list_url': reverse('warehouse_pages:stock-list'),
            'detail_api_url': reverse('warehouse:stock-detail', args=[self.kwargs['pk']]),
        })
        return context


# Warehouse transfers


class TransferListPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'inventory/list.html'
    permission_required = ('warehouse.view_warehousetransfer',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_write = all_warehouse_access(warehouse_scope(user))
        can_add = can_write and has_role_permissions(user, ('warehouse.add_warehousetransfer',))
        can_change = can_write and has_role_permissions(user, ('warehouse.change_warehousetransfer',))
        can_delete = can_write and has_role_permissions(user, ('warehouse.delete_warehousetransfer',))
        context.update({
            'page_section': 'warehouses', 'page_mode': 'transfer-list', 'page_label': 'Warehouse transfers',
            'section_label': 'Warehouses', 'resource': {'singular': 'transfer', 'plural': 'transfers'},
            'list_url': reverse('warehouse_pages:transfer-list'),
            'add_url': reverse('warehouse_pages:add-transfer'),
            'list_api_url': reverse('warehouse:transfer-list-view'),
            'view_url_template': reverse('warehouse_pages:transfer-detail', args=[0]),
            'can_add': can_add,
            'secondary_url': reverse('warehouse_pages:import-transfer') if can_add else '',
            'secondary_label': 'Import CSV',
            'can_delete': can_delete,
            'list_description': 'Move products between warehouses. Completed transfers are read-only.',
            'columns': [{'key': key, 'label': label, 'type': kind} for key, label, kind in [
                ('transfer_number', 'Transfer number', 'text'), ('transfer_date', 'Date', 'text'),
                ('source_warehouse_name', 'From', 'text'), ('destination_warehouse_name', 'To', 'text'),
                ('product_summary', 'Products', 'text'), ('item_count', 'Lines', 'text'),
                ('is_completed', 'Completed', 'boolean'), ('actions', 'Actions', 'edit'),
            ]],
        })
        if can_change:
            context.update({
                'edit_url_template': reverse('warehouse_pages:edit-transfer', args=[0]),
                'edit_disabled_field': 'is_completed',
                'complete_api_url': reverse('warehouse:transfer-complete'),
                'complete_id_field': 'transfer_id', 'complete_result_key': 'warehouse_transfer',
                'complete_label': 'transfer',
            })
        if can_delete:
            context['delete_url_template'] = reverse('warehouse:transfer-detail', args=[0])
            context['delete_disabled_field'] = 'is_completed'
        return context


class TransferAddPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    requires_all_warehouses = True
    template_name = 'warehouse/transfer_form.html'
    permission_required = ('warehouse.view_warehousetransfer', 'warehouse.add_warehousetransfer')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'warehouses', 'page_mode': 'transfer-add', 'page_label': 'Add warehouse transfer',
            'section_label': 'Warehouses', 'resource': {'singular': 'transfer', 'plural': 'transfers'},
            'form_heading': 'Add warehouse transfer', 'save_label': 'Create transfer',
            'form_description': 'Choose the source, destination and products. Stock moves when you complete the transfer.',
            'fields_template': 'warehouse/transfer_fields.html',
            'list_url': reverse('warehouse_pages:transfer-list'),
            'create_api_url': reverse('warehouse:transfer-list'),
            'options_api_url': reverse('warehouse:transfer-options'),
            'today': timezone.localdate(),
        })
        return context


class TransferImportPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    requires_all_warehouses = TransferAddPageView.requires_all_warehouses
    permission_required = TransferAddPageView.permission_required
    template_name = 'inventory/add.html'

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='warehouses', page_mode='transfer-import', page_label='Import warehouse transfer',
            section_label='Warehouses', resource={'singular': 'transfer', 'plural': 'transfers'},
            form_heading='Import warehouse transfer', save_label='Import draft',
            form_description='Upload product quantities to create a draft transfer. Stock moves when you complete it.',
            fields_template='warehouse/transfer_import_fields.html',
            list_url=reverse('warehouse_pages:transfer-list'),
            create_api_url=reverse('warehouse:transfer-import'),
            warehouse_fields=(('source_warehouse', 'Source warehouse'),
                              ('destination_warehouse', 'Destination warehouse')),
            warehouses=list(WareHouse.objects.filter(is_active=True).order_by('name', 'pk')),
            max_csv_rows=f'{MAX_TRANSFER_CSV_ROWS:,}',
            **kwargs,
        )


class TransferEditPageView(TransferAddPageView):
    permission_required = ('warehouse.view_warehousetransfer', 'warehouse.change_warehousetransfer')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_mode': 'transfer-edit', 'page_label': 'Edit warehouse transfer',
            'form_heading': 'Edit warehouse transfer', 'save_label': 'Save changes', 'form_method': 'PATCH',
            'create_api_url': reverse('warehouse:transfer-update', args=[self.kwargs['pk']]),
            'detail_api_url': reverse('warehouse:transfer-detail', args=[self.kwargs['pk']]),
            'options_api_url': reverse('warehouse:transfer-edit-options'),
            'readonly_field': 'is_completed', 'readonly_message': 'Completed transfers are read-only. Return to the transfer list.',
        })
        return context


class TransferDetailPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    template_name = 'warehouse/transfer_detail.html'
    permission_required = ('warehouse.view_warehousetransfer',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_section': 'warehouses', 'page_mode': 'transfer-detail', 'page_label': 'Transfer details',
            'list_url': reverse('warehouse_pages:transfer-list'),
            'detail_api_url': reverse('warehouse:transfer-detail', args=[self.kwargs['pk']]),
        })
        return context


# Stock adjustments


class AdjustmentPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = ('warehouse.view_stockadjustment',)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'pk' in self.kwargs:
            scope = warehouse_scope(self.request.user)
            get_object_or_404(scoped_queryset(StockAdjustment.objects.all(), scope), pk=self.kwargs['pk'])
            context['detail_api_url'] = reverse('warehouse:adjustment-detail', args=[self.kwargs['pk']])
        context.update({
            'page_section': 'warehouses', 'section_label': 'Warehouses',
            'resource': {'singular': 'adjustment', 'plural': 'adjustments'},
            'list_url': reverse('warehouse_pages:adjustment-list'),
        })
        return context


class AdjustmentListPageView(AdjustmentPageView):
    template_name = 'inventory/list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_delete = has_role_permissions(user, ('warehouse.delete_stockadjustment',))
        context.update({
            'page_mode': 'adjustment-list', 'page_label': 'Stock adjustments', 'list_heading': 'Stock adjustments',
            'hide_list_hint': True, 'list_description': 'Review drafts and completed stock adjustments.',
            'add_url': reverse('warehouse_pages:add-adjustment'),
            'list_api_url': reverse('warehouse:adjustment-list-view'),
            'view_url_template': reverse('warehouse_pages:adjustment-detail', args=[0]),
            'can_add': has_role_permissions(user, ('warehouse.add_stockadjustment',)), 'can_delete': can_delete,
            'columns': [{'key': key, 'label': label, 'type': kind} for key, label, kind in [
                ('adjustment_number', 'Adjustment number', 'text'), ('adjustment_date', 'Date', 'text'),
                ('warehouse_name', 'Warehouse', 'text'), ('item_count', 'Lines', 'text'),
                ('status_label', 'Status', 'text'), ('actions', 'Actions', 'edit'),
            ]],
        })
        if has_role_permissions(user, ('warehouse.change_stockadjustment',)):
            context.update({
                'edit_url_template': reverse('warehouse_pages:edit-adjustment', args=[0]),
                'edit_disabled_field': 'is_completed',
                'complete_api_url': reverse('warehouse:adjustment-complete'),
                'complete_id_field': 'adjustment_id', 'complete_result_key': 'stock_adjustment',
                'complete_label': 'adjustment',
            })
        if can_delete:
            context['delete_url_template'] = reverse('warehouse:adjustment-detail', args=[0])
            context['delete_disabled_field'] = 'is_completed'
        return context


class AdjustmentAddPageView(AdjustmentPageView):
    template_name = 'warehouse/adjustment_form.html'
    permission_required = ('warehouse.view_stockadjustment', 'warehouse.add_stockadjustment')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_mode': 'adjustment-add', 'form_heading': 'Add stock adjustment', 'save_label': 'Save draft',
            'create_api_url': reverse('warehouse:adjustment-list'),
            'options_api_url': reverse('warehouse:adjustment-options'), 'today': timezone.localdate(),
        })
        return context


class AdjustmentEditPageView(AdjustmentAddPageView):
    permission_required = ('warehouse.view_stockadjustment', 'warehouse.change_stockadjustment')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'page_mode': 'adjustment-edit', 'form_heading': 'Edit stock adjustment',
            'form_method': 'PATCH', 'save_label': 'Save changes',
            'create_api_url': reverse('warehouse:adjustment-update', args=[self.kwargs['pk']]),
            'options_api_url': reverse('warehouse:adjustment-edit-options'),
        })
        return context


class AdjustmentDetailPageView(AdjustmentPageView):
    template_name = 'warehouse/adjustment_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['page_mode'] = 'adjustment-detail'
        return context


# Stock counts


@method_decorator(never_cache, name='dispatch')
class StockCountPageView(WarehouseScopePageMixin, ProtectedAccountPageView):
    permission_required = VIEW_COUNT
    list_url = reverse_lazy('warehouse_pages:stock-count-list')

    def get_context_data(self, **kwargs):
        return super().get_context_data(page_section='warehouses', page_mode='stock-count',
                                        page_label='Stock counts', list_url=self.list_url, **kwargs)

    def get_count(self, pk, *, finalized=False):
        scope = warehouse_scope(self.request.user)
        records = scoped_queryset(StockCount.objects.select_related('adjustment'), scope)
        if finalized:
            records = records.filter(status=StockCount.Status.FINALIZED)
        return get_object_or_404(records, pk=pk)


class StockCountListPageView(StockCountPageView):
    template_name = 'warehouse/stock_count_list.html'

    def get(self, request, *args, **kwargs):
        page, size = count_page(warehouse_scope(request.user), request.GET)
        ordering = request.GET.get('ordering', '-created_at')
        if ordering.removeprefix('-') not in COUNT_ORDERING:
            ordering = '-created_at'
        visible = set(request.GET.getlist('column'))
        columns = [{
            'key': key, 'label': label, 'sortable': key in COUNT_ORDERING,
            'sort': f'-{key}' if ordering == key else key,
            'aria_sort': 'ascending' if ordering == key else 'descending' if ordering == f'-{key}' else None,
            'visible': not visible or key in visible or key == 'reference_no',
        } for key, label in LIST_COLUMNS]
        context = self.get_context_data(
            page=page, page_size=size, ordering=ordering, columns=columns, search=request.GET.get('q', ''),
            can_create=has_role_permissions(request.user, ADD_COUNT),
            can_finalize=has_role_permissions(request.user, FINALIZE_COUNT),
        )
        file_type = request.GET.get('export')
        if file_type in ('csv', 'xlsx', 'pdf'):
            try:
                return export_stock_counts(file_type, page.object_list, columns)
            except ReportUnavailable as exc:
                context['errors'] = form_errors(exc.detail)
                return self.render_to_response(context, status=exc.status_code)
        return self.render_to_response(context)


class StockCountCreatePageView(StockCountPageView):
    template_name = 'warehouse/stock_count_create.html'
    permission_required = ADD_COUNT

    def get_context_data(self, **kwargs):
        return super().get_context_data(**count_options(warehouse_scope(self.request.user)), **kwargs)

    def post(self, request):
        submitted = request.POST
        serializer = StockCountCreateSerializer(data={
            'warehouse': submitted.get('warehouse'), 'count_type': submitted.get('count_type'),
            'category': submitted.get('category') or None, 'brand': submitted.get('brand') or None,
            'blind_count': submitted.get('blind_count') == 'on',
        })
        try:
            serializer.is_valid(raise_exception=True)
            create_stock_count(request.user, **serializer.validated_data)
        except APIException as exc:
            return self.render_to_response(self.get_context_data(values=submitted, errors=form_errors(exc.detail)),
                                           status=exc.status_code)
        return redirect('warehouse_pages:stock-count-list')


class StockCountFinalizePageView(StockCountPageView):
    template_name = 'warehouse/stock_count_finalize.html'
    permission_required = FINALIZE_COUNT

    def form_context(self, count, *, method='inline', entries=(), errors=()):
        by_sku = {row['sku']: row.get('counted_qty', '') for row in entries
                  if isinstance(row, dict) and isinstance(row.get('sku'), str)}
        return self.get_context_data(
            count=count, rows=[(item, by_sku.get(item.sku, '')) for item in count.items.all()],
            method=method, errors=errors,
        )

    def review_response(self, count, differences, *, token=None, errors=(), status=200):
        context = self.get_context_data(
            count=count, differences=differences, review_token=token, errors=errors,
            can_create_adjustment=has_role_permissions(self.request.user, DRAFT_COUNT_ADJUSTMENT),
        )
        return self.render_to_response(context, status=status)

    def get(self, request, pk):
        count = self.get_count(pk)
        if count.status == StockCount.Status.FINALIZED:
            return redirect('warehouse_pages:stock-count-report', pk=pk)
        return self.render_to_response(self.form_context(count))

    def post(self, request, pk):
        count = self.get_count(pk)
        action = request.POST.get('adjustment_action')
        if action == 'cancel' and count.status == StockCount.Status.FINALIZED:
            return redirect(self.list_url)
        if count.status == StockCount.Status.FINALIZED:
            return redirect('warehouse_pages:stock-count-report', pk=pk)

        method = request.POST.get('input_method', 'inline')
        token = request.POST.get('adjustment_review')
        salt = f'warehouse.stock-count-adjustment.{request.user.pk}.{count.pk}'
        items = list(count.items.all())
        entries = []
        differences = []
        try:
            if action is not None or token is not None:
                try:
                    if action not in ('create', 'cancel') or not token:
                        raise signing.BadSignature
                    quantities = signing.loads(token, salt=salt)
                    if len(quantities) != len(items):
                        raise signing.BadSignature
                except signing.BadSignature as exc:
                    raise ValidationError('Submit the counts again to review the adjustment.') from exc
                entries = [{'sku': item.sku, 'counted_qty': quantity} for item, quantity in zip(items, quantities)]
                payload = {'items': entries}
            elif method == 'csv':
                payload = {'file': request.FILES.get('file')}
            else:
                encoded = request.POST.get('inline_counts')
                if encoded:
                    try:
                        entries = json.loads(encoded)
                    except (ValueError, RecursionError):
                        entries = None
                else:
                    entries = [{'sku': item.sku, 'counted_qty': request.POST.get(f'count_{item.pk}', '')}
                               for item in items]
                payload = {'items': entries}

            serializer = StockCountFinalizeSerializer(data=payload)
            serializer.is_valid(raise_exception=True)
            validated = serializer.validated_data['entries']
            match_counts(items, validated)
            differences = [item for item in items if item.variance_qty]
            if differences and not action and not count.blind_count:
                review = [decimal_text(item.counted_qty) for item in items]
                token = signing.dumps(review, salt=salt, compress=True)
                return self.review_response(count, differences, token=token)

            count, finalized_now = finalize_stock_count(request.user, pk, validated, create_adjustment=action == 'create')
        except APIException as exc:
            errors = form_errors(exc.detail)
            if differences and token:
                return self.review_response(count, differences, token=token, errors=errors, status=exc.status_code)
            context = self.form_context(count, method=method, entries=entries if isinstance(entries, list) else (),
                                        errors=errors)
            return self.render_to_response(context, status=exc.status_code)

        if action == 'cancel':
            return redirect(self.list_url)
        if finalized_now and action == 'create' and count.adjustment_id:
            messages.success(request, 'Draft stock adjustment created.')
        # A blind count reveals variances only after the submitted quantities are locked.
        if finalized_now and count.blind_count and differences and not action:
            return self.review_response(count, differences)
        return redirect('warehouse_pages:stock-count-report', pk=pk)


class StockCountReportPageView(StockCountPageView):
    template_name = 'warehouse/stock_count_report.html'

    def get_context_data(self, **kwargs):
        count = self.get_count(self.kwargs['pk'], finalized=True)
        items = list(count.items.all())
        summary = summarize_count(items)
        return super().get_context_data(
            count=count, items=items, summary=summary,
            can_create_adjustment=(
                not count.adjustment_id and (summary['overage_items'] or summary['shortage_items'])
                and has_role_permissions(self.request.user, DRAFT_COUNT_ADJUSTMENT)
            ),
            can_view_adjustment=has_role_permissions(self.request.user, ('warehouse.view_stockadjustment',)), **kwargs,
        )

    def post(self, request, pk):
        try:
            created = create_finalized_count_adjustment(request.user, pk)
        except APIException as exc:
            return self.render_to_response(self.get_context_data(errors=form_errors(exc.detail)), status=exc.status_code)
        if created:
            messages.success(request, 'Draft stock adjustment created.')
        return redirect('warehouse_pages:stock-count-report', pk=pk)
