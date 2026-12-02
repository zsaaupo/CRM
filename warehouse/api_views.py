from django.db import OperationalError, transaction
from django.db.models import Prefetch
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import GenericAPIView, RetrieveAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from accounting.api_views import AccountTransferListCreateAPIView, ExpenseListCreateAPIView, IncomeListCreateAPIView
from common.views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, RecordInUse,
)
from purchase.api_views import PurchaseOrderListAPIView, PurchaseReturnListAPIView
from sale.api_views import QuotationListCreateAPIView, SalesOrderListAPIView, SalesReturnListAPIView

from .models import RoleWarehouseAccess, Stock, StockCount, WareHouse, WarehouseTransfer, WarehouseTransferItem
from .scope import WarehouseAccessBusy, WarehouseScopeAPIMixin, all_warehouse_access, is_lock_or_deadlock
from .serializers import (
    ADJUSTMENT_RECORDS, AdjustmentCompleteSerializer, ReportDateRange, RoleWarehouseAccessFilterSerializer,
    RoleWarehouseAccessOptionsFilterSerializer, RoleWarehouseAccessSerializer, StockAdjustmentSerializer,
    StockChartFilterSerializer, StockCountCreateSerializer, StockCountFinalizeSerializer, StockCountSerializer,
    StockFilterSerializer, StockReadSerializer, TransferCompleteSerializer, WareHouseSerializer,
    WarehouseTransferImportSerializer, WarehouseTransferSerializer,
)
from .services import (
    ACTIVITY_REPORT_SPECS, ADD_COUNT, AdjustmentBusy, FINALIZE_COUNT, TransferBusy, VIEW_COUNT,
    activity_report_filter, adjustment_form_options, complete_adjustment, complete_transfer, count_page,
    count_sheet, create_stock_count, delete_stock_adjustment, delete_warehouse_transfer, finalize_stock_count,
    lock_assignment_write, managed_assignments, role_warehouse_access_options, stock_chart_summary,
    stock_count_detail_payload, stock_count_options_payload, transfer_csv_template, transfer_form_options,
    transfer_queryset,
)


class ConcurrencyConflictMixin:
    busy_exception = TransferBusy

    def handle_exception(self, exc):
        if isinstance(exc, OperationalError) and is_lock_or_deadlock(exc):
            exc = self.busy_exception()
        return super().handle_exception(exc)


# Warehouses & stock


class WarehouseRecordScopeMixin(WarehouseScopeAPIMixin):
    warehouse_lookup = 'pk'


class WareHouseListCreateAPIView(WarehouseRecordScopeMixin, BaseListCreateAPIView):
    serializer_class = WareHouseSerializer
    queryset = WareHouse.objects.all()
    response_key = 'warehouse'
    search_fields = ['name', 'code', 'address', 'phone', 'email']


class WareHouseListAPIView(WarehouseRecordScopeMixin, BaseListAPIView):
    serializer_class = WareHouseSerializer
    queryset = WareHouse.objects.all()
    search_fields = WareHouseListCreateAPIView.search_fields


class WareHouseDetailAPIView(WarehouseRecordScopeMixin, BaseDetailAPIView):
    serializer_class = WareHouseSerializer
    queryset = WareHouse.objects.all()


class WareHouseUpdateAPIView(WarehouseRecordScopeMixin, BaseUpdateAPIView):
    serializer_class = WareHouseSerializer
    queryset = WareHouse.objects.all()


class StockListAPIView(WarehouseScopeAPIMixin, BaseListAPIView):
    serializer_class = StockReadSerializer
    queryset = Stock.objects.select_related('warehouse', 'product__unit')
    search_fields = ['warehouse__name', 'warehouse__code', 'product__name', 'product__sku']
    ordering = ['warehouse__name', 'product__name', 'pk']

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = StockFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        return queryset.filter(**{f'{name}_id': value for name, value in filters.validated_data.items()})


@method_decorator(never_cache, name='dispatch')
class StockDetailAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, RetrieveAPIView):
    serializer_class = StockReadSerializer
    queryset = StockListAPIView.queryset
    http_method_names = ['get', 'head', 'options']


@method_decorator(never_cache, name='dispatch')
class StockChartAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = ('warehouse.view_stock',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        filters = StockChartFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        return Response(stock_chart_summary(request.warehouse_scope, filters.validated_data.get('warehouse')))


# Warehouse transfers


class WarehouseTransferAPIMixin(ConcurrencyConflictMixin):
    busy_exception = TransferBusy
    role_permissions_only = True
    serializer_class = WarehouseTransferSerializer
    queryset = WarehouseTransfer.objects.select_related('source_warehouse', 'destination_warehouse').prefetch_related(
        Prefetch('items', queryset=WarehouseTransferItem.objects.select_related('product', 'unit')))
    response_key = 'warehouse_transfer'
    ordering = ['-transfer_date', '-pk']
    search_fields = ['transfer_number', 'source_warehouse__name', 'destination_warehouse__name',
                     'items__product__name', 'items__product__sku', 'notes']

    def get_permissions(self):
        from .scope import HasWarehouseAccess

        return [*super().get_permissions(), HasWarehouseAccess()]

    def get_queryset(self):
        return transfer_queryset(
            super().get_queryset(), self.request.warehouse_scope,
            write=self.request.method in ('PUT', 'PATCH', 'DELETE'),
        ).distinct()


class WarehouseTransferListCreateAPIView(WarehouseTransferAPIMixin, BaseListCreateAPIView):
    pass


class WarehouseTransferImportAPIView(WarehouseTransferListCreateAPIView):
    serializer_class = WarehouseTransferImportSerializer
    parser_classes = [MultiPartParser]
    required_permissions = ('warehouse.add_warehousetransfer',)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method.lower() in self.http_method_names and not all_warehouse_access(request.warehouse_scope):
            raise PermissionDenied('Importing a transfer requires access to both warehouses.')

    def get(self, request):
        return transfer_csv_template()


class WarehouseTransferListAPIView(WarehouseTransferAPIMixin, BaseListAPIView):
    pass


class WarehouseTransferDetailAPIView(WarehouseTransferAPIMixin, BaseDetailAPIView):
    def perform_destroy(self, instance):
        try:
            delete_warehouse_transfer(instance.pk, self.request.user)
        except ProtectedError as exc:
            raise RecordInUse() from exc


class WarehouseTransferUpdateAPIView(WarehouseTransferAPIMixin, BaseUpdateAPIView):
    pass


@method_decorator(never_cache, name='dispatch')
class TransferCompleteAPIView(WarehouseTransferAPIMixin, BaseAPIMixin, GenericAPIView):
    serializer_class = TransferCompleteSerializer
    required_permissions = ('warehouse.change_warehousetransfer',)
    http_method_names = ['post', 'options']

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, completed_now = complete_transfer(request.user, serializer.validated_data['transfer_id'])
        return Response({
            'message': 'Transfer completed and stock updated in both warehouses.' if completed_now
                       else 'Transfer was already completed. Stock was not moved again.',
            'completed_now': completed_now,
            'warehouse_transfer': WarehouseTransferSerializer(record, context=self.get_serializer_context()).data,
        })


@method_decorator(never_cache, name='dispatch')
class TransferOptionsAPIView(WarehouseTransferAPIMixin, BaseAPIMixin, APIView):
    required_permissions = ('warehouse.add_warehousetransfer',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(transfer_form_options(request.warehouse_scope))


class TransferEditOptionsAPIView(TransferOptionsAPIView):
    required_permissions = ('warehouse.view_warehousetransfer', 'warehouse.change_warehousetransfer')


# Role warehouse access


class RoleWarehouseAccessAPIMixin(ConcurrencyConflictMixin):
    busy_exception = WarehouseAccessBusy
    role_permissions_only = True
    required_permissions = ('warehouse.manage_warehouse_access',)
    serializer_class = RoleWarehouseAccessSerializer
    queryset = RoleWarehouseAccess.objects.select_related('role', 'warehouse')
    response_key = 'role_warehouse_access'
    search_fields = ['role__name', 'warehouse__name', 'warehouse__code']
    ordering = ['role_id', 'pk']

    def get_queryset(self):
        queryset = managed_assignments(super().get_queryset(), self.request.user)
        # Preserve omission: BooleanField treats missing HTML/query fields as False.
        filters = RoleWarehouseAccessFilterSerializer(data=self.request.query_params.dict())
        filters.is_valid(raise_exception=True)
        return queryset.filter(**filters.validated_data)

    @transaction.atomic
    def perform_destroy(self, instance):
        _, current = lock_assignment_write(self.request.user, instance.role_id, instance.pk)
        super().perform_destroy(current)


class RoleWarehouseAccessListCreateAPIView(RoleWarehouseAccessAPIMixin, BaseListCreateAPIView):
    pass


class RoleWarehouseAccessListAPIView(RoleWarehouseAccessAPIMixin, BaseListAPIView):
    pass


class RoleWarehouseAccessDetailAPIView(RoleWarehouseAccessAPIMixin, BaseDetailAPIView):
    pass


class RoleWarehouseAccessUpdateAPIView(RoleWarehouseAccessAPIMixin, BaseUpdateAPIView):
    pass


@method_decorator(never_cache, name='dispatch')
class RoleWarehouseAccessOptionsAPIView(BaseAPIMixin, APIView):
    role_permissions_only = True
    required_permissions = ('warehouse.manage_warehouse_access',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        filters = RoleWarehouseAccessOptionsFilterSerializer(data=request.query_params.dict())
        filters.is_valid(raise_exception=True)
        role, assignment, warehouses, can_assign_all = role_warehouse_access_options(
            request.user, filters.validated_data['role'],
        )
        return Response({
            'role': role.pk,
            'assignment': RoleWarehouseAccessSerializer(assignment).data if assignment else None,
            'warehouse': warehouses,
            'can_assign_all': can_assign_all,
            'can_create': True,
            'can_change': True,
        })


# Stock adjustments


class StockAdjustmentAPIMixin(ConcurrencyConflictMixin, WarehouseScopeAPIMixin):
    busy_exception = AdjustmentBusy
    queryset = ADJUSTMENT_RECORDS
    serializer_class = StockAdjustmentSerializer
    response_key = 'stock_adjustment'
    ordering = ['-adjustment_date', '-pk']
    search_fields = ['adjustment_number', 'warehouse__name', 'notes', 'items__product__name', 'items__product__sku']

    def get_queryset(self):
        return super().get_queryset().distinct()


class StockAdjustmentListCreateAPIView(StockAdjustmentAPIMixin, BaseListCreateAPIView):
    pass


class StockAdjustmentListAPIView(StockAdjustmentAPIMixin, BaseListAPIView):
    pass


class StockAdjustmentDetailAPIView(StockAdjustmentAPIMixin, BaseDetailAPIView):
    def perform_destroy(self, instance):
        try:
            delete_stock_adjustment(instance.pk, self.request.user, lambda: self.check_permissions(self.request))
        except ProtectedError as exc:
            raise RecordInUse() from exc


class StockAdjustmentUpdateAPIView(StockAdjustmentAPIMixin, BaseUpdateAPIView):
    pass


@method_decorator(never_cache, name='dispatch')
class AdjustmentCompleteAPIView(StockAdjustmentAPIMixin, BaseAPIMixin, GenericAPIView):
    serializer_class = AdjustmentCompleteSerializer
    required_permissions = ('warehouse.change_stockadjustment',)
    http_method_names = ['post', 'options']

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, completed_now = complete_adjustment(request.user, serializer.validated_data['adjustment_id'])
        record = ADJUSTMENT_RECORDS.get(pk=record.pk)
        return Response({
            'message': 'Adjustment completed and stock updated.' if completed_now else 'This adjustment is already completed.',
            'completed_now': completed_now,
            'stock_adjustment': StockAdjustmentSerializer(record, context=self.get_serializer_context()).data,
        })


@method_decorator(never_cache, name='dispatch')
class AdjustmentOptionsAPIView(StockAdjustmentAPIMixin, BaseAPIMixin, APIView):
    required_permissions = ('warehouse.add_stockadjustment',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(adjustment_form_options(request.warehouse_scope))


class AdjustmentEditOptionsAPIView(AdjustmentOptionsAPIView):
    required_permissions = ('warehouse.view_stockadjustment', 'warehouse.change_stockadjustment')


# Stock counts


@method_decorator(never_cache, name='dispatch')
class StockCountAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, GenericAPIView):
    queryset = StockCount.objects.all()
    serializer_class = StockCountSerializer
    required_permissions = VIEW_COUNT
    http_method_names = ['get', 'head', 'options']

    def get_count(self, pk, *, finalized=False):
        counts = self.get_queryset().select_related('adjustment')
        if finalized:
            counts = counts.filter(status=StockCount.Status.FINALIZED)
        return get_object_or_404(counts, pk=pk)

    def header(self, count):
        return self.get_serializer(count).data


class StockCountListAPIView(StockCountAPIView):
    required_permissions = {'GET': VIEW_COUNT, 'POST': ADD_COUNT}
    http_method_names = ['get', 'head', 'post', 'options']

    def get(self, request):
        page, size = count_page(request.warehouse_scope, request.query_params)
        return Response({
            'count': page.paginator.count, 'page': page.number, 'page_size': size,
            'next': self.page_link(page.next_page_number()) if page.has_next() else None,
            'previous': self.page_link(page.previous_page_number()) if page.has_previous() else None,
            'results': self.get_serializer(page.object_list, many=True).data,
        })

    def page_link(self, number):
        query = self.request.query_params.copy()
        query['page'] = number
        return self.request.build_absolute_uri(f'?{query.urlencode()}')

    def post(self, request):
        serializer = StockCountCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        count = create_stock_count(request.user, **serializer.validated_data)
        return Response({'message': 'Stock count created.', 'stock_count': self.header(count)}, status=201)


class StockCountOptionsAPIView(StockCountAPIView):
    required_permissions = ADD_COUNT

    def get(self, request):
        return Response(stock_count_options_payload(request.warehouse_scope))


class StockCountDetailAPIView(StockCountAPIView):
    finalized = False

    def get(self, request, pk):
        count = self.get_count(pk, finalized=self.finalized)
        return Response(stock_count_detail_payload(count, self.header(count)))


class StockCountReportAPIView(StockCountDetailAPIView):
    finalized = True


class StockCountFinalizeAPIView(StockCountAPIView):
    http_method_names = ['post', 'options']
    required_permissions = FINALIZE_COUNT

    def post(self, request, pk):
        count = self.get_count(pk)
        serializer = StockCountFinalizeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        count, finalized_now = finalize_stock_count(request.user, count.pk, data['entries'],
                                                    create_adjustment=data['create_adjustment'])
        return Response({
            'message': 'Stock count finalized.' if finalized_now else 'This stock count is already finalized.',
            'finalized_now': finalized_now, 'stock_count': self.header(count),
        })


class StockCountFileAPIView(StockCountAPIView):
    final = False

    def get(self, request, pk):
        return count_sheet(self.get_count(pk, finalized=self.final), final=self.final)


# Warehouse activity reports


class WarehouseActivity:
    """Narrow an existing permission-checked list to the selected warehouse."""
    http_method_names = ['get', 'head', 'options']
    warehouse_fields = ('warehouse_id',)
    activity_date = 'date'

    def get_queryset(self):
        period = ReportDateRange(data=self.request.query_params)
        period.is_valid(raise_exception=True)
        match = activity_report_filter(
            self.request.warehouse_scope,
            self.kwargs['warehouse_id'],
            self.warehouse_fields,
            self.activity_date,
            period.validated_data,
        )
        return super().get_queryset().filter(match)


class SalesReport(WarehouseActivity, SalesOrderListAPIView):
    activity_date = 'order_date'


class PurchaseReport(WarehouseActivity, PurchaseOrderListAPIView):
    activity_date = 'order_date'


class SalesReturnReport(WarehouseActivity, SalesReturnListAPIView):
    activity_date = 'return_date'
    warehouse_fields = ('sales_order__warehouse_id',)


class PurchaseReturnReport(WarehouseActivity, PurchaseReturnListAPIView):
    activity_date = 'return_date'
    warehouse_fields = ('purchase_order__warehouse_id',)


class ExpenseReport(WarehouseActivity, ExpenseListCreateAPIView):
    pass


class IncomeReport(WarehouseActivity, IncomeListCreateAPIView):
    pass


class QuotationReport(WarehouseActivity, QuotationListCreateAPIView):
    activity_date = 'order_date'


class StockTransferReport(WarehouseActivity, WarehouseTransferListAPIView):
    activity_date = 'transfer_date'
    warehouse_fields = ('source_warehouse_id', 'destination_warehouse_id')


class FinancialTransferReport(WarehouseActivity, AccountTransferListCreateAPIView):
    warehouse_fields = ('source_account__warehouse_id', 'destination_account__warehouse_id')
    kind = None

    def get_queryset(self):
        return super().get_queryset().filter(transfer_type=self.kind)


class FundTransferReport(FinancialTransferReport):
    kind = 'fund_transfer'


class MoneyTransferReport(FinancialTransferReport):
    kind = 'money_transfer'


ACTIVITY_REPORT_VIEWS = {
    'sales': SalesReport,
    'purchases': PurchaseReport,
    'sales-returns': SalesReturnReport,
    'purchase-returns': PurchaseReturnReport,
    'expenses': ExpenseReport,
    'income': IncomeReport,
    'quotations': QuotationReport,
    'stock-transfers': StockTransferReport,
    'fund-transfers': FundTransferReport,
    'money-transfers': MoneyTransferReport,
}

REPORTS = {
    key: (label, ACTIVITY_REPORT_VIEWS[key], columns)
    for key, (label, _, columns) in ACTIVITY_REPORT_SPECS.items()
}
