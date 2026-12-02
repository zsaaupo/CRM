from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Prefetch
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.permissions import has_role_permissions
from common.error_response import error_response
from common.views import BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, RecordInUse
from people.models import Party
from warehouse.scope import HasWarehouseAccess, WarehouseScopeAPIMixin, lock_warehouse_scope, scoped_queryset, warehouse_scope

from .forms import AmountForm, CouponForm, ExpiryForm, GiftCardForm
from .models import Chalan, ChalanItem, Courier, Delivery, DeliveryStatus, GiftCard, PackingSlip, SalesOrder, SalesOrderItem, SalesQuotation, SalesReturn, SalesReturnItem
from .permissions import (
    ACTION_PERMISSIONS, CHALAN_ADD, CHALAN_ITEM_VIEW, CHALAN_VIEW, DELIVERY_ASSIGN, DELIVERY_CHANGE, DELIVERY_VIEW,
    PACKING_SLIP_GENERATE, PACKING_SLIP_VIEW, POS_PERMS, QUOTE_ADD, QUOTE_DETAIL, RETURN_CREATE, RETURN_EDIT,
    RETURN_WRITE, SALES_ADD_PERMISSIONS,
)
from .serializers import (
    CartInput, ChalanDetailSerializer, ChalanSerializer, ChalanWriteSerializer, CheckoutInput, CourierSerializer,
    DeliveryAssignmentSerializer, DeliveryDetailSerializer, DeliverySerializer, DeliveryTransitionSerializer,
    PackingSlipSerializer, QuotationDetailSerializer, QuotationSerializer, QuotationWriteSerializer,
    ReturnCompleteSerializer, SaleCompleteSerializer, SalesOrderCSVImportSerializer, SalesOrderCreateSerializer,
    SalesOrderDetailSerializer, SalesOrderItemFilterSerializer, SalesOrderItemSerializer, SalesOrderSerializer,
    SalesReturnDetailSerializer, SalesReturnSerializer, SalesReturnWriteSerializer, TicketInput, validate_input,
)
from .services import (
    QuotationBusy, ReturnBusy, SaleBusy, apply_quotation_action, assign_delivery, cancel_pos_ticket, card_data,
    chalan_form_options, complete_return, complete_sale, coupon_data, coupon_discount, deactivate_instruments,
    delete_chalan, delete_order, delete_quotation, delete_sales_return, export_instruments_table, generate_packing_slip,
    get_pos_ticket, has_instrument_permission, insert_coded, is_lock_or_deadlock, issue_card, list_instruments,
    lock_chalan, lock_order, manage_gift_card_action, pos_catalog, pos_customers, pos_history, pos_quote,
    require_instrument_permission, sale_csv_template, sales_form_options, sales_return_options, save_ticket,
    scoped_returns, ticket_info, transition_delivery, update_delivery, validate_card,
)


class ConcurrencyConflictMixin:
    busy_exception = SaleBusy

    def handle_exception(self, exc):
        if isinstance(exc, OperationalError) and is_lock_or_deadlock(exc):
            exc = self.busy_exception()
        return super().handle_exception(exc)


# Sales orders


class SalesConcurrencyMixin(ConcurrencyConflictMixin):
    busy_exception = SaleBusy


class SalesOrderListCreateAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseListCreateAPIView):
    serializer_class = SalesOrderSerializer
    queryset = SalesOrder.objects.select_related(
        'currency', 'status', 'customer', 'warehouse', 'payment_account',
    ).prefetch_related('items')
    response_key = 'sales_order'
    search_fields = ['order_number', 'customer__name', 'customer__code', 'customer_reference', 'notes']
    ordering = ['-order_date', '-pk']

    def get_serializer_class(self):
        return SalesOrderCreateSerializer if self.request.method == 'POST' else SalesOrderSerializer

    def perform_create(self, serializer):
        if serializer.validated_data.get('items') and not has_role_permissions(self.request.user, ('sale.add_salesorderitem',)):
            raise PermissionDenied('You do not have permission to add sale order items.')
        super().perform_create(serializer)


class SalesOrderImportAPIView(SalesOrderListCreateAPIView):
    required_permissions = SALES_ADD_PERMISSIONS
    serializer_class = SalesOrderCSVImportSerializer
    parser_classes = [MultiPartParser]

    def get_serializer_class(self):
        return self.serializer_class

    def get(self, request):
        return sale_csv_template()


class SalesOrderListAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseListAPIView):
    serializer_class = SalesOrderSerializer
    queryset = SalesOrderListCreateAPIView.queryset
    search_fields = SalesOrderListCreateAPIView.search_fields
    ordering = SalesOrderListCreateAPIView.ordering


class SalesOrderDetailAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseDetailAPIView):
    serializer_class = SalesOrderDetailSerializer
    queryset = SalesOrderListCreateAPIView.queryset

    def get_serializer_class(self):
        return SalesOrderCreateSerializer if self.request.method in ('PUT', 'PATCH') else SalesOrderDetailSerializer

    def perform_destroy(self, instance):
        try:
            delete_order(instance, self.request)
        except ProtectedError as exc:
            raise RecordInUse() from exc


class SalesOrderUpdateAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseUpdateAPIView):
    serializer_class = SalesOrderCreateSerializer
    queryset = SalesOrderListCreateAPIView.queryset


class SalesOrderItemQuerysetMixin:
    search_fields = ['sales_order__order_number', 'product__name', 'product__sku', 'description']
    ordering = ['sales_order_id', 'line_number', 'pk']

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = SalesOrderItemFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        order_id = filters.validated_data.get('sales_order')
        return queryset.filter(sales_order_id=order_id) if order_id is not None else queryset


class SalesOrderItemListCreateAPIView(SalesConcurrencyMixin, SalesOrderItemQuerysetMixin, WarehouseScopeAPIMixin, BaseListCreateAPIView):
    warehouse_lookup = 'sales_order__warehouse_id'
    serializer_class = SalesOrderItemSerializer
    queryset = SalesOrderItem.objects.select_related('sales_order', 'product', 'unit')
    response_key = 'sales_order_item'


class SalesOrderItemListAPIView(SalesConcurrencyMixin, SalesOrderItemQuerysetMixin, WarehouseScopeAPIMixin, BaseListAPIView):
    warehouse_lookup = 'sales_order__warehouse_id'
    serializer_class = SalesOrderItemSerializer
    queryset = SalesOrderItemListCreateAPIView.queryset


class SalesOrderItemDetailAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseDetailAPIView):
    warehouse_lookup = 'sales_order__warehouse_id'
    serializer_class = SalesOrderItemSerializer
    queryset = SalesOrderItemListCreateAPIView.queryset

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_order(instance.sales_order_id, self.request.user)
        super().perform_destroy(instance)


class SalesOrderItemUpdateAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseUpdateAPIView):
    warehouse_lookup = 'sales_order__warehouse_id'
    serializer_class = SalesOrderItemSerializer
    queryset = SalesOrderItemListCreateAPIView.queryset


@method_decorator(never_cache, name='dispatch')
class SaleCompleteAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, GenericAPIView):
    serializer_class = SaleCompleteSerializer
    required_permissions = ('sale.change_salesorder',)
    http_method_names = ['post', 'options']

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order, completed_now = complete_sale(request.user, serializer.validated_data['sale_id'])
        return Response({
            'message': 'Sale completed and stock updated.' if completed_now else 'Sale was already completed.',
            'completed_now': completed_now,
            'sales_order': SalesOrderDetailSerializer(order, context=self.get_serializer_context()).data,
        })


@method_decorator(never_cache, name='dispatch')
class SalesOptionsAPIView(SalesConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    """Reference data for sale creation without catalog management permissions."""

    required_permissions = SALES_ADD_PERMISSIONS
    http_method_names = ['get', 'head', 'options']
    customer_queryset = Party.objects.filter(is_customer=True)
    include_payment_accounts = True
    include_products = True

    def get(self, request):
        return Response(sales_form_options(
            request.user,
            request.warehouse_scope,
            customer_queryset=self.customer_queryset,
            include_products=self.include_products,
            include_payment_accounts=self.include_payment_accounts,
        ))


class SalesEditOptionsAPIView(SalesOptionsAPIView):
    required_permissions = ('sale.view_salesorder', 'sale.change_salesorder', 'sale.view_salesorderitem')


class SalesImportOptionsAPIView(SalesOptionsAPIView):
    include_products = False


# Sales quotations


class QuotationConcurrencyMixin(ConcurrencyConflictMixin):
    busy_exception = QuotationBusy


class QuotationResource(QuotationConcurrencyMixin, WarehouseScopeAPIMixin):
    queryset = SalesQuotation.objects.select_related('customer', 'warehouse').prefetch_related('items__product', 'items__unit')
    search_fields = ['quotation_number', 'customer__name', 'customer__code', 'customer_reference']
    ordering = ['-order_date', '-pk']


class QuotationListCreateAPIView(QuotationResource, BaseListCreateAPIView):
    response_key = 'sales_quotation'

    @property
    def required_permissions(self):
        return {**super().required_permissions, 'POST': QUOTE_ADD}

    def get_serializer_class(self):
        return QuotationWriteSerializer if self.request.method == 'POST' else QuotationSerializer


class QuotationDetailAPIView(QuotationResource, BaseDetailAPIView):
    def get_serializer_class(self):
        return QuotationWriteSerializer if self.request.method in ('PATCH', 'PUT') else QuotationDetailSerializer

    def perform_destroy(self, instance):
        try:
            delete_quotation(instance.pk, self.request.user)
        except ProtectedError as exc:
            raise RecordInUse() from exc


class QuotationOptionsAPIView(QuotationConcurrencyMixin, SalesOptionsAPIView):
    edit = False
    customer_queryset = Party.objects.filter(is_active=True, is_customer=True)
    include_payment_accounts = False

    @property
    def required_permissions(self):
        return (*QUOTE_DETAIL, 'sale.change_salesquotation') if self.edit else QUOTE_ADD


@method_decorator(never_cache, name='dispatch')
class QuotationActionAPIView(QuotationConcurrencyMixin, BaseAPIMixin, APIView):
    role_permissions_only = True
    http_method_names = ['post', 'options']

    @property
    def required_permissions(self):
        return ACTION_PERMISSIONS.get(self.kwargs['action'], ())

    def post(self, request, pk, action):
        payment_account = None
        if action == 'convert' and 'payment_account' in request.data:
            payment_account = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(
                request.data['payment_account'],
            )
        quotation = apply_quotation_action(request.user, pk, action, payment_account=payment_account)
        data = QuotationDetailSerializer(quotation, context={'request': request}).data
        return Response({'sales_quotation': data, 'quotation_url': reverse('sale_pages:quotation-detail', args=[quotation.pk])})


# Chalans & packing slips


class ChalanQuerysetMixin(WarehouseScopeAPIMixin):
    queryset = Chalan.objects.select_related('customer', 'warehouse', 'delivery')
    serializer_class = ChalanSerializer
    search_fields = ['chalan_number', 'customer__name', 'customer__code', 'customer_reference']
    ordering = ['-chalan_date', '-pk']


class ChalanListCreateAPIView(ChalanQuerysetMixin, BaseListCreateAPIView):
    required_permissions = {'GET': CHALAN_VIEW, 'POST': CHALAN_ADD}
    queryset = ChalanQuerysetMixin.queryset.prefetch_related('items')
    response_key = 'chalan'

    def get_serializer_class(self):
        return ChalanWriteSerializer if self.request.method == 'POST' else super().get_serializer_class()


class ChalanListAPIView(ChalanQuerysetMixin, BaseListAPIView):
    queryset = ChalanListCreateAPIView.queryset


class ChalanDetailAPIView(ChalanQuerysetMixin, BaseDetailAPIView):
    def get_queryset(self):
        records = super().get_queryset()
        if self.request.method in ('GET', 'HEAD'):
            if has_role_permissions(self.request.user, CHALAN_ITEM_VIEW):
                return records.prefetch_related(Prefetch('items', queryset=ChalanItem.objects.select_related('product', 'unit')))
            return records.prefetch_related('items')
        return records

    def get_serializer_class(self):
        return ChalanWriteSerializer if self.request.method in ('PUT', 'PATCH') else ChalanDetailSerializer

    def perform_destroy(self, instance):
        try:
            delete_chalan(instance.pk, self.request.user)
        except ProtectedError as exc:
            raise RecordInUse() from exc


class ChalanUpdateAPIView(ChalanQuerysetMixin, BaseUpdateAPIView):
    serializer_class = ChalanWriteSerializer


@method_decorator(never_cache, name='dispatch')
class ChalanOptionsAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = CHALAN_ADD
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(chalan_form_options(request.user, request.warehouse_scope))


class PackingSlipListAPIView(WarehouseScopeAPIMixin, BaseListAPIView):
    required_permissions = PACKING_SLIP_VIEW
    warehouse_lookup = 'chalan__warehouse_id'
    queryset = PackingSlip.objects.select_related('chalan__customer', 'chalan__warehouse')
    serializer_class = PackingSlipSerializer
    search_fields = ['slip_number', 'chalan__chalan_number', 'chalan__customer__name', 'chalan__customer__code']
    ordering = ['-created_at', '-pk']


@method_decorator(never_cache, name='dispatch')
class PackingSlipGenerateAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = PACKING_SLIP_GENERATE
    http_method_names = ['post', 'options']

    def post(self, request, pk):
        with transaction.atomic():
            scope = lock_warehouse_scope(request.user)
            self.check_permissions(request)
            slip, created = generate_packing_slip(scope, request.user.get_username(), pk)
        return Response({'packing_slip': PackingSlipSerializer(slip).data, 'created': created},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


# Couriers & deliveries


class CourierListCreateAPIView(BaseListCreateAPIView):
    queryset = Courier.objects.all()
    serializer_class = CourierSerializer
    response_key = 'courier'
    role_permissions_only = True
    search_fields = ['name', 'contact_person', 'phone', 'email']


class CourierDetailAPIView(BaseDetailAPIView):
    queryset = Courier.objects.all()
    serializer_class = CourierSerializer
    role_permissions_only = True
    http_method_names = ['get', 'put', 'patch', 'head', 'options']


class DeliveryListAPIView(WarehouseScopeAPIMixin, BaseListAPIView):
    required_permissions = DELIVERY_VIEW
    warehouse_lookup = 'chalan__warehouse_id'
    queryset = Delivery.objects.select_related('chalan__customer', 'chalan__warehouse', 'courier')
    serializer_class = DeliverySerializer
    search_fields = ['chalan__chalan_number', 'chalan__customer__name', 'courier__name', 'tracking_number']
    ordering = ['-updated_at', '-pk']

    def get_queryset(self):
        queryset = super().get_queryset()
        state = self.request.query_params.get('status', '')
        if state and state not in DeliveryStatus.values:
            raise ValidationError({'status': 'Choose a valid delivery status.'})
        return queryset.filter(status=state) if state else queryset


@method_decorator(never_cache, name='dispatch')
class DeliveryActionAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    def lock_scope(self, request):
        scope = lock_warehouse_scope(request.user)
        self.check_permissions(request)
        return scope

    def lock_delivery(self, request, pk):
        scope = self.lock_scope(request)
        chalan = lock_chalan(scope, delivery__pk=pk)
        return get_object_or_404(Delivery.objects.select_for_update(), chalan=chalan, pk=pk), scope


class DeliveryAssignmentAPIView(DeliveryActionAPIView):
    required_permissions = DELIVERY_ASSIGN
    http_method_names = ['post', 'options']

    @transaction.atomic
    def post(self, request, pk):
        chalan = lock_chalan(self.lock_scope(request), pk=pk)
        serializer = DeliveryAssignmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, created = assign_delivery(chalan, serializer.validated_data, request.user.get_username())
        return Response({'delivery': DeliverySerializer(record).data, 'created': created},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class DeliveryDetailAPIView(DeliveryActionAPIView):
    required_permissions = {'GET': DELIVERY_VIEW, 'PATCH': DELIVERY_CHANGE}
    http_method_names = ['get', 'patch', 'head', 'options']

    def get(self, request, pk):
        records = DeliveryListAPIView.queryset.select_related('chalan__packing_slip', 'chalan__delivery_payment__account')
        records = records.prefetch_related('status_updates')
        record = get_object_or_404(scoped_queryset(records, request.warehouse_scope, 'chalan__warehouse_id'), pk=pk)
        return Response(DeliveryDetailSerializer(record, context={'request': request}).data)

    @transaction.atomic
    def patch(self, request, pk):
        record, _ = self.lock_delivery(request, pk)
        serializer = DeliveryAssignmentSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        record = update_delivery(record, serializer.validated_data, request.user.get_username())
        return Response(DeliverySerializer(record).data)


class DeliveryTransitionAPIView(DeliveryActionAPIView):
    required_permissions = DELIVERY_CHANGE
    http_method_names = ['post', 'options']

    @transaction.atomic
    def post(self, request, pk):
        record, scope = self.lock_delivery(request, pk)
        serializer = DeliveryTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        changed = transition_delivery(record, serializer.validated_data, request.user, scope)
        return Response({'delivery': DeliverySerializer(record).data, 'changed': changed})


# Sales returns


class SalesReturnResource(ConcurrencyConflictMixin):
    busy_exception = ReturnBusy
    role_permissions_only = True
    queryset = SalesReturn.objects.select_related('sales_order__warehouse', 'sales_order__customer')
    search_fields = ['return_number', 'sales_order__order_number', 'sales_order__customer__name', 'notes']
    ordering = ['-return_date', '-pk']

    def get_permissions(self):
        return [*super().get_permissions(), HasWarehouseAccess()]

    def get_queryset(self):
        return scoped_returns(super().get_queryset(), self.request.warehouse_scope)


class SalesReturnListCreateAPIView(SalesReturnResource, BaseListCreateAPIView):
    response_key = 'sales_return'

    @property
    def required_permissions(self):
        return {**super().required_permissions, 'POST': RETURN_WRITE}

    def get_serializer_class(self):
        return SalesReturnWriteSerializer if self.request.method == 'POST' else SalesReturnSerializer


class SalesReturnListAPIView(SalesReturnResource, BaseListAPIView):
    serializer_class = SalesReturnSerializer


class SalesReturnDetailAPIView(SalesReturnResource, BaseDetailAPIView):
    def get_serializer_class(self):
        return SalesReturnWriteSerializer if self.request.method in ('PATCH', 'PUT') else SalesReturnDetailSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if has_role_permissions(self.request.user, ('sale.view_salesreturnitem',)):
            return queryset.prefetch_related(Prefetch('items', queryset=SalesReturnItem.objects.select_related(
                'sales_order_item__unit', 'sales_order_item__product')))
        return queryset

    def perform_destroy(self, instance):
        try:
            delete_sales_return(instance.pk, self.request.user)
        except ProtectedError as exc:
            raise RecordInUse() from exc


class SalesReturnUpdateAPIView(SalesReturnResource, BaseUpdateAPIView):
    serializer_class = SalesReturnWriteSerializer


@method_decorator(never_cache, name='dispatch')
class SalesReturnCompleteAPIView(SalesReturnResource, BaseAPIMixin, APIView):
    required_permissions = ('sale.change_salesreturn',)
    http_method_names = ['post', 'options']

    def post(self, request):
        serializer = ReturnCompleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, completed_now = complete_return(request.user, serializer.validated_data['return_id'])
        return Response({
            'message': 'Return completed and stock restored.' if completed_now else 'Return was already completed.',
            'completed_now': completed_now, 'sales_return': SalesReturnSerializer(record).data,
        })


@method_decorator(never_cache, name='dispatch')
class SalesReturnOptionsAPIView(SalesReturnResource, BaseAPIMixin, APIView):
    http_method_names = ['get', 'head', 'options']

    @property
    def required_permissions(self):
        return RETURN_EDIT if 'pk' in self.kwargs else RETURN_CREATE

    def get(self, request, pk=None):
        order_id = None
        if pk is None and 'sales_order' in request.query_params:
            field = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
            try:
                order_id = field.run_validation(request.query_params['sales_order'])
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({'sales_order': exc.detail}) from exc
        return Response(sales_return_options(request.warehouse_scope, self.queryset, pk=pk, order_id=order_id))


# Point of sale


def pos_scope(request):
    if not has_role_permissions(request.user, POS_PERMS):
        raise PermissionDenied()
    return warehouse_scope(request.user)


@never_cache
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def catalog(request):
    scope = pos_scope(request)
    p = request.query_params
    warehouse_id = serializers.IntegerField(min_value=1).run_validation(p.get('warehouse'))
    date = serializers.DateField().run_validation(p.get('date', timezone.localdate()))
    category = serializers.IntegerField(min_value=1).run_validation(p['category']) if p.get('category') else None
    brand = serializers.IntegerField(min_value=1).run_validation(p['brand']) if p.get('brand') else None
    return Response(pos_catalog(
        scope, warehouse_id, date,
        scan=p.get('scan', '').strip(),
        search=p.get('q', '').strip(),
        category=category,
        brand=brand,
        featured=p.get('featured') == '1',
        page_number=p.get('page'),
    ))


@never_cache
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def customers(request):
    pos_scope(request)
    customer_id = (
        serializers.IntegerField(min_value=1).run_validation(request.query_params['id'])
        if request.query_params.get('id') else None
    )
    return Response(pos_customers(customer_id=customer_id, search=request.query_params.get('q', '').strip()))


@never_cache
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def quote(request):
    scope = pos_scope(request)
    cart = validate_input(CartInput, request.data)
    return Response(pos_quote(cart, scope))


@never_cache
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def write_ticket(request, checkout):
    pos_scope(request)
    data = validate_input(CheckoutInput if checkout else TicketInput, request.data)
    try:
        ticket = save_ticket(request.user, data, checkout=checkout)
    except (OperationalError, IntegrityError) as exc:
        if isinstance(exc, IntegrityError) or is_lock_or_deadlock(exc):
            raise SaleBusy() from exc
        raise
    return Response({**ticket_info(ticket), 'receipt': ticket.receipt})


@never_cache
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def history(request):
    scope = pos_scope(request)
    warehouse_id = serializers.IntegerField(min_value=1).run_validation(request.query_params.get('warehouse'))
    return Response(pos_history(scope, request.user, warehouse_id, page_number=request.query_params.get('page')))


@never_cache
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def ticket_detail(request, key):
    scope = pos_scope(request)
    if request.method == 'GET':
        ticket = get_pos_ticket(scope, request.user, key)
        return Response({**ticket_info(ticket), 'cart': ticket.cart, 'receipt': ticket.receipt})
    revision = serializers.IntegerField(min_value=1).run_validation(request.data.get('revision'))
    cancel_pos_ticket(request.user, key, revision)
    return Response({'cancelled': True})


# Coupons & gift cards


def checked(form):
    if not form.is_valid():
        raise ValidationError(dict(form.errors))
    return form.cleaned_data


def handle_instrument_conflict(exc):
    if isinstance(exc, IntegrityError) or is_lock_or_deadlock(exc):
        return error_response(409, code='instrument_conflict',
                              message='Concurrent update. Refresh and retry with the same request key.')
    raise exc


@never_cache
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def collection(request, is_card):
    if request.method == 'GET':
        require_instrument_permission(request.user, 'view', is_card)
        report = list_instruments(is_card, request.query_params)
        if request.query_params.get('export'):
            return export_instruments_table(report, request.query_params, is_card)
        return Response(report)
    require_instrument_permission(request.user, 'add', is_card)
    payload = request.data.copy()
    if is_card:
        for key in ('customer', 'user'):
            if key + '_id' in payload:
                payload[key] = request.data[key + '_id']
    data = checked(GiftCardForm(payload) if is_card else CouponForm(payload))
    try:
        if is_card:
            return Response(card_data(issue_card(data, request.user)), status=201)
        from .models import Coupon

        coupon = insert_coded(Coupon, 'coupon', data.pop('code'), created_by=request.user, **data)
        return Response(coupon_data(coupon), status=201)
    except (IntegrityError, OperationalError) as exc:
        return handle_instrument_conflict(exc)


@never_cache
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def validate_instrument(request, is_card):
    if not has_instrument_permission(request.user, 'view', is_card):
        from warehouse.scope import has_warehouse_scope

        if not has_warehouse_scope(request.user) or not has_role_permissions(request.user, ('sale.add_salesorder',)):
            raise PermissionDenied
    if is_card:
        card = get_object_or_404(GiftCard, card_no=request.data.get('card_no'))
        try:
            customer = int(request.data.get('customer_id') or 0)
        except (TypeError, ValueError):
            raise ValidationError('Invalid customer ID.')
        validate_card(card, customer, request.user.pk)
        result = dict(valid=True, balance=format(card.balance, '.2f'), expired_date=card.expired_date)
        if 'payable_amount' in request.data:
            due = checked(AmountForm({'amount': request.data['payable_amount']}))['amount']
            tender = min(due, card.balance)
            result.update(tender_amount=format(tender, '.2f'), remaining_due=format(due - tender, '.2f'))
        return Response(result)
    from .models import Coupon

    coupon = get_object_or_404(Coupon, code=str(request.data.get('code', '')).upper())
    value = checked(AmountForm({'amount': request.data.get('subtotal')}))['amount']
    return Response(dict(valid=True, discount=format(coupon_discount(coupon, value), '.2f')))


@never_cache
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def manage_instrument(request, is_card, action, pk=None):
    require_instrument_permission(request.user, 'change', is_card)
    try:
        if action == 'deactivate':
            raw_ids = request.data.getlist('ids') if hasattr(request.data, 'getlist') else request.data.get('ids')
            return Response({'updated': deactivate_instruments(is_card, raw_ids)})
        return Response(manage_gift_card_action(pk, action, request.data, request.user, checked, AmountForm, ExpiryForm))
    except (IntegrityError, OperationalError) as exc:
        return handle_instrument_conflict(exc)
