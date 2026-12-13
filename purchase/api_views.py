from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Prefetch, Subquery
from django.utils.crypto import salted_hmac
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from account.permissions import has_role_permissions
from accounting.models import PurchasePayment
from common.concurrency import is_operational_lock_error as _is_lock_error
from common.views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, ConcurrencyConflictMixin,
)
from inventory.services.order_csv import order_csv_template
from warehouse.scope import HasWarehouseAccess, WarehouseScopeAPIMixin, lock_warehouse_scope, scoped_queryset

from .models import PurchaseOrder, PurchaseOrderItem, PurchaseReturn, PurchaseReturnItem
from .permissions import PURCHASE_ADD_PERMISSIONS, RAW_MATERIAL_PURCHASE_PERMISSIONS
from .serializers import (
    PurchaseOrderCSVImportSerializer, PurchaseOrderCreateSerializer, PurchaseOrderDetailSerializer,
    PurchaseOrderItemFilterSerializer, PurchaseOrderItemSerializer, PurchaseOrderSerializer, PurchaseReceiveSerializer,
    PurchaseReturnDetailSerializer, PurchaseReturnSerializer, PurchaseReturnWriteSerializer, ReturnCompleteSerializer,
    RawMaterialPurchaseSerializer,
)
from .services.returns import RETURN_CREATE, RETURN_EDIT, RETURN_WRITE, ReturnBusy, complete_return, scoped_returns
from .services.services import (
    PurchaseBusy, PurchaseDeleteGuardMixin, delete_purchase_return, purchase_form_options, purchase_return_options,
    receive_purchase,
)


class PurchaseConcurrencyMixin(ConcurrencyConflictMixin):
    busy_exception = PurchaseBusy


class PurchaseOrderListCreateAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseListCreateAPIView):
    serializer_class = PurchaseOrderSerializer
    queryset = PurchaseOrder.objects.select_related(
        'currency', 'status', 'supplier', 'warehouse', 'payment_account',
    ).prefetch_related('items')
    response_key = 'purchase_order'
    search_fields = ['order_number', 'supplier__name', 'supplier__code', 'supplier_reference', 'notes']
    ordering = ['-order_date', '-pk']

    def get_serializer_class(self):
        return PurchaseOrderCreateSerializer if self.request.method == 'POST' else PurchaseOrderSerializer

    def perform_create(self, serializer):
        if serializer.validated_data.get('items') and not has_role_permissions(self.request.user, ('purchase.add_purchaseorderitem',)):
            raise PermissionDenied('You do not have permission to add purchase order items.')
        super().perform_create(serializer)


class PurchaseOrderImportAPIView(PurchaseOrderListCreateAPIView):
    required_permissions = PURCHASE_ADD_PERMISSIONS
    serializer_class = PurchaseOrderCSVImportSerializer
    parser_classes = [MultiPartParser]

    def get_serializer_class(self):
        return self.serializer_class

    def get(self, request):
        return order_csv_template('purchase-import-template.csv')


class PurchaseOrderListAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseListAPIView):
    serializer_class = PurchaseOrderSerializer
    queryset = PurchaseOrderListCreateAPIView.queryset
    search_fields = PurchaseOrderListCreateAPIView.search_fields
    ordering = PurchaseOrderListCreateAPIView.ordering


class PurchaseOrderDetailAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, PurchaseDeleteGuardMixin, BaseDetailAPIView):
    serializer_class = PurchaseOrderDetailSerializer
    queryset = PurchaseOrderListCreateAPIView.queryset.annotate(posted_payment_amount=Subquery(
        PurchasePayment.objects.filter(purchase_order_id=OuterRef('pk'), purchase_return__isnull=True)
        .order_by().values('amount')[:1],
    ))

    def get_serializer_class(self):
        return PurchaseOrderCreateSerializer if self.request.method in ('PUT', 'PATCH') else PurchaseOrderDetailSerializer


class PurchaseOrderUpdateAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseUpdateAPIView):
    serializer_class = PurchaseOrderCreateSerializer
    queryset = PurchaseOrderListCreateAPIView.queryset


class PurchaseOrderItemQuerysetMixin:
    search_fields = ['purchase_order__order_number', 'product__name', 'product__sku', 'description']
    ordering = ['purchase_order_id', 'line_number', 'pk']

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = PurchaseOrderItemFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        order_id = filters.validated_data.get('purchase_order')
        return queryset.filter(purchase_order_id=order_id) if order_id is not None else queryset


class PurchaseOrderItemListCreateAPIView(PurchaseConcurrencyMixin, PurchaseOrderItemQuerysetMixin, WarehouseScopeAPIMixin, BaseListCreateAPIView):
    warehouse_lookup = "purchase_order__warehouse_id"
    serializer_class = PurchaseOrderItemSerializer
    queryset = PurchaseOrderItem.objects.select_related('purchase_order', 'product', 'unit')
    response_key = 'purchase_order_item'


class PurchaseOrderItemListAPIView(PurchaseConcurrencyMixin, PurchaseOrderItemQuerysetMixin, WarehouseScopeAPIMixin, BaseListAPIView):
    warehouse_lookup = "purchase_order__warehouse_id"
    serializer_class = PurchaseOrderItemSerializer
    queryset = PurchaseOrderItemListCreateAPIView.queryset


class PurchaseOrderItemDetailAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, PurchaseDeleteGuardMixin, BaseDetailAPIView):
    warehouse_lookup = "purchase_order__warehouse_id"
    serializer_class = PurchaseOrderItemSerializer
    queryset = PurchaseOrderItemListCreateAPIView.queryset


class PurchaseOrderItemUpdateAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseUpdateAPIView):
    warehouse_lookup = "purchase_order__warehouse_id"
    serializer_class = PurchaseOrderItemSerializer
    queryset = PurchaseOrderItemListCreateAPIView.queryset


@method_decorator(never_cache, name='dispatch')
class PurchaseReceiveAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, GenericAPIView):
    serializer_class = PurchaseReceiveSerializer
    required_permissions = ('purchase.change_purchaseorder',)
    http_method_names = ['post', 'options']

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order, received_now = receive_purchase(request.user, serializer.validated_data['purchase_id'])
        return Response({
            'message': 'Purchase received and stock updated.' if received_now else 'Purchase was already received. Stock was not added again.',
            'received_now': received_now,
            'purchase_order': PurchaseOrderDetailSerializer(order, context=self.get_serializer_context()).data,
        })


@method_decorator(never_cache, name='dispatch')
class RawMaterialPurchaseAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, GenericAPIView):
    serializer_class = RawMaterialPurchaseSerializer
    required_permissions = RAW_MATERIAL_PURCHASE_PERMISSIONS
    http_method_names = ['post', 'options']

    @transaction.atomic
    def post(self, request):
        scope = lock_warehouse_scope(request.user)
        self.check_permissions(request)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        request_key = serializer.validated_data.pop('request_key')
        # Give a retry the same normal-format order number so it cannot receive stock twice.
        digest = salted_hmac('purchase.raw-material-receipt', f'{request.user.pk}:{request_key}', algorithm='sha256')
        number = f'PO-{digest.hexdigest()[:32].upper()}'
        existing = scoped_queryset(PurchaseOrder.objects.filter(order_number=number, is_received=True), scope).first()
        if existing is not None:
            order, received_now = existing, False
        else:
            actor = request.user.get_username()
            try:
                pending = serializer.save(order_number=number, create_by=actor, modified_by=actor)
            except IntegrityError as exc:
                raise PurchaseBusy() from exc
            order, received_now = receive_purchase(request.user, pending.pk)
        return Response({
            'message': 'Purchase received and stock updated.' if received_now else 'This purchase was already received.',
            'received_now': received_now,
            'purchase_order': PurchaseOrderDetailSerializer(order, context=self.get_serializer_context()).data,
        }, status=201 if received_now else 200)


@method_decorator(never_cache, name='dispatch')
class PurchaseOptionsAPIView(PurchaseConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    """Reference data for purchase creation without catalog management permissions."""

    required_permissions = PURCHASE_ADD_PERMISSIONS
    http_method_names = ['get', 'head', 'options']
    include_products = True

    def get(self, request):
        return Response(purchase_form_options(
            request.user, request.warehouse_scope, include_products=self.include_products,
        ))


class PurchaseEditOptionsAPIView(PurchaseOptionsAPIView):
    required_permissions = ('purchase.view_purchaseorder', 'purchase.change_purchaseorder', 'purchase.view_purchaseorderitem')


class PurchaseImportOptionsAPIView(PurchaseOptionsAPIView):
    include_products = False


# ==============================================================================
# Purchase Returns (merged from return_api.py)
# ==============================================================================

class PurchaseReturnResource(ConcurrencyConflictMixin):
    busy_exception = ReturnBusy
    role_permissions_only = True
    queryset = PurchaseReturn.objects.select_related('purchase_order__warehouse', 'purchase_order__supplier')
    search_fields = ['return_number', 'purchase_order__order_number', 'purchase_order__supplier__name', 'notes']
    ordering = ['-return_date', '-pk']

    def get_permissions(self):
        return [*super().get_permissions(), HasWarehouseAccess()]

    def get_queryset(self):
        return scoped_returns(super().get_queryset(), self.request.warehouse_scope)


class PurchaseReturnListCreateAPIView(PurchaseReturnResource, BaseListCreateAPIView):
    response_key = 'purchase_return'

    @property
    def required_permissions(self):
        return {**super().required_permissions, 'POST': RETURN_WRITE}

    def get_serializer_class(self):
        return PurchaseReturnWriteSerializer if self.request.method == 'POST' else PurchaseReturnSerializer


class PurchaseReturnListAPIView(PurchaseReturnResource, BaseListAPIView):
    serializer_class = PurchaseReturnSerializer


class PurchaseReturnDetailAPIView(PurchaseReturnResource, BaseDetailAPIView):
    def get_serializer_class(self):
        return PurchaseReturnWriteSerializer if self.request.method in ('PATCH', 'PUT') else PurchaseReturnDetailSerializer

    def get_queryset(self):
        queryset = super().get_queryset().select_related('refund_payment')
        if has_role_permissions(self.request.user, ('purchase.view_purchasereturnitem',)):
            return queryset.prefetch_related(Prefetch('items', queryset=PurchaseReturnItem.objects.select_related(
                'purchase_order_item__unit', 'purchase_order_item__product')))
        return queryset

    def perform_destroy(self, instance):
        delete_purchase_return(instance.pk, self.request.user)


class PurchaseReturnUpdateAPIView(PurchaseReturnResource, BaseUpdateAPIView):
    serializer_class = PurchaseReturnWriteSerializer


@method_decorator(never_cache, name='dispatch')
class PurchaseReturnCompleteAPIView(PurchaseReturnResource, BaseAPIMixin, APIView):
    required_permissions = ('purchase.change_purchasereturn',)
    http_method_names = ['post', 'options']

    def post(self, request):
        serializer = ReturnCompleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, completed_now = complete_return(request.user, serializer.validated_data['return_id'])
        return Response({
            'message': 'Return completed and stock deducted.' if completed_now else 'Return was already completed.',
            'completed_now': completed_now, 'purchase_return': PurchaseReturnSerializer(record).data,
        })


@method_decorator(never_cache, name='dispatch')
class PurchaseReturnOptionsAPIView(PurchaseReturnResource, BaseAPIMixin, APIView):
    http_method_names = ['get', 'head', 'options']

    @property
    def required_permissions(self):
        return RETURN_EDIT if 'pk' in self.kwargs else RETURN_CREATE

    def get(self, request, pk=None):
        purchase_order_param = request.query_params['purchase_order'] if 'purchase_order' in request.query_params else None
        return Response(purchase_return_options(
            request.warehouse_scope, self.queryset, pk=pk, purchase_order_param=purchase_order_param,
        ))
