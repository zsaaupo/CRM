from django.db import OperationalError, transaction
from django.db.models.deletion import ProtectedError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from account.permissions import has_role_permissions
from common.services.reorder_queries import with_on_hand
from common.views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, RecordInUse,
)
from warehouse.scope import WarehouseScopeAPIMixin

from .models import BillOfMaterials, BOMComponent, ProductionMaterialLine, ProductionOrder, RawMaterial
from .permissions import BOM_ADD, BOM_VIEW, PRODUCTION_ADD
from .serializers import (
    BOMComponentFilterSerializer, BOMComponentSerializer, BOMPreviewSerializer,
    BillOfMaterialsCreateSerializer, BillOfMaterialsDetailSerializer, BillOfMaterialsSerializer,
    ProductionCompleteSerializer, ProductionLineFilterSerializer, ProductionMaterialLineSerializer,
    ProductionOrderCreateSerializer, ProductionOrderDetailSerializer, ProductionOrderSerializer,
    RawMaterialDetailSerializer, RawMaterialSerializer,
)
from .services.services import (
    ProductionBusy, bom_form_options, complete_production, delete_bom, delete_production_order,
    lock_production_order, lock_raw_material, preview_bom_requirements, production_order_form_options,
    raw_material_form_options,
)


class RawMaterialListCreateAPIView(WarehouseScopeAPIMixin, BaseListCreateAPIView):
    queryset = with_on_hand(RawMaterial.objects.select_related(
        'warehouse', 'product__unit', 'product__currency', 'product__status',
    ))
    serializer_class = RawMaterialSerializer
    response_key = 'raw_material'
    search_fields = ['product__name', 'product__sku', 'product__barcode']
    ordering = RawMaterial._meta.ordering


class RawMaterialListAPIView(WarehouseScopeAPIMixin, BaseListAPIView):
    queryset = RawMaterialListCreateAPIView.queryset
    serializer_class = RawMaterialSerializer
    search_fields = RawMaterialListCreateAPIView.search_fields
    ordering = RawMaterialListCreateAPIView.ordering


class RawMaterialDetailAPIView(WarehouseScopeAPIMixin, BaseDetailAPIView):
    queryset = RawMaterialListCreateAPIView.queryset.select_related('product__category', 'product__supplier')
    serializer_class = RawMaterialSerializer

    def get_serializer_class(self):
        if self.request.method in ('GET', 'HEAD'):
            return RawMaterialDetailSerializer
        return super().get_serializer_class()

    @transaction.atomic
    def perform_destroy(self, instance):
        instance = lock_raw_material(instance.pk, self.request.user)
        self.check_permissions(self.request)
        BaseDetailAPIView.perform_destroy(self, instance.product)


class RawMaterialUpdateAPIView(WarehouseScopeAPIMixin, BaseUpdateAPIView):
    queryset = RawMaterialListCreateAPIView.queryset
    serializer_class = RawMaterialSerializer


@method_decorator(never_cache, name='dispatch')
class RawMaterialOptionsAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = ('raw_material.add_rawmaterial',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request, pk=None):
        return Response(raw_material_form_options(request.user, request.warehouse_scope, pk=pk))


class RawMaterialEditOptionsAPIView(RawMaterialOptionsAPIView):
    required_permissions = ('raw_material.view_rawmaterial', 'raw_material.change_rawmaterial')


class ParentFilterQuerysetMixin:
    filter_serializer_class = None
    filter_param = None

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = self.filter_serializer_class(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        value = filters.validated_data.get(self.filter_param)
        return queryset.filter(**{f'{self.filter_param}_id': value}) if value is not None else queryset


class ProductionConcurrencyMixin:
    def handle_exception(self, exc):
        if isinstance(exc, OperationalError) and ('locked' in str(exc).lower() or 'deadlock' in str(exc).lower()):
            exc = ProductionBusy()
        return super().handle_exception(exc)


class BOMListCreateAPIView(BaseListCreateAPIView):
    serializer_class = BillOfMaterialsSerializer
    queryset = BillOfMaterials.objects.select_related('finished_product', 'finished_product__unit')
    response_key = 'bom'
    search_fields = ['bom_code', 'name', 'finished_product__name', 'finished_product__sku']
    ordering = ['name', 'pk']

    def get_serializer_class(self):
        return BillOfMaterialsCreateSerializer if self.request.method == 'POST' else BillOfMaterialsSerializer

    def perform_create(self, serializer):
        if not has_role_permissions(self.request.user, BOM_ADD):
            raise PermissionDenied('You do not have permission to add Bills of Materials and components.')
        super().perform_create(serializer)


class BOMListAPIView(BaseListAPIView):
    serializer_class = BillOfMaterialsSerializer
    queryset = BOMListCreateAPIView.queryset
    search_fields = BOMListCreateAPIView.search_fields
    ordering = BOMListCreateAPIView.ordering


class BOMDetailAPIView(BaseDetailAPIView):
    serializer_class = BillOfMaterialsDetailSerializer
    queryset = BOMListCreateAPIView.queryset.prefetch_related(
        'components__raw_material__unit', 'components__unit',
    )

    def get_serializer_class(self):
        return BillOfMaterialsCreateSerializer if self.request.method in ('PUT', 'PATCH') else BillOfMaterialsDetailSerializer

    def perform_destroy(self, instance):
        try:
            delete_bom(instance, self.request)
        except ProtectedError as exc:
            raise RecordInUse('This BOM is used by production orders and cannot be deleted.') from exc


class BOMUpdateAPIView(BaseUpdateAPIView):
    serializer_class = BillOfMaterialsCreateSerializer
    queryset = BOMListCreateAPIView.queryset


class BOMComponentQuerysetMixin(ParentFilterQuerysetMixin):
    search_fields = ['bom__bom_code', 'bom__name', 'raw_material__name', 'raw_material__sku']
    ordering = ['bom_id', 'line_number', 'pk']
    filter_serializer_class = BOMComponentFilterSerializer
    filter_param = 'bom'


class BOMComponentListCreateAPIView(BOMComponentQuerysetMixin, BaseListCreateAPIView):
    serializer_class = BOMComponentSerializer
    queryset = BOMComponent.objects.select_related('bom', 'raw_material__unit', 'unit')
    response_key = 'bom_component'


class BOMComponentListAPIView(BOMComponentQuerysetMixin, BaseListAPIView):
    serializer_class = BOMComponentSerializer
    queryset = BOMComponentListCreateAPIView.queryset


class BOMComponentDetailAPIView(BaseDetailAPIView):
    serializer_class = BOMComponentSerializer
    queryset = BOMComponentListCreateAPIView.queryset


class BOMComponentUpdateAPIView(BaseUpdateAPIView):
    serializer_class = BOMComponentSerializer
    queryset = BOMComponentListCreateAPIView.queryset


@method_decorator(never_cache, name='dispatch')
class BOMOptionsAPIView(BaseAPIMixin, APIView):
    required_permissions = BOM_ADD
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(bom_form_options())


class BOMEditOptionsAPIView(BOMOptionsAPIView):
    required_permissions = ('raw_material.view_billofmaterials', 'raw_material.change_billofmaterials',
                            'raw_material.view_bomcomponent')


@method_decorator(never_cache, name='dispatch')
class BOMPreviewAPIView(BaseAPIMixin, GenericAPIView):
    required_permissions = BOM_VIEW
    serializer_class = BOMPreviewSerializer
    http_method_names = ['get', 'post', 'options']

    def get(self, request):
        return self.preview(request.query_params)

    def post(self, request):
        return self.preview(request.data)

    def preview(self, raw_data):
        serializer = self.get_serializer(data=raw_data)
        serializer.is_valid(raise_exception=True)
        return Response(preview_bom_requirements(
            self.request.user,
            serializer.validated_data['bom'],
            serializer.validated_data['output_qty'],
            warehouse_id=serializer.validated_data.get('warehouse'),
        ))


class ProductionOrderListCreateAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseListCreateAPIView):
    serializer_class = ProductionOrderSerializer
    queryset = ProductionOrder.objects.select_related(
        'warehouse', 'bom', 'finished_product', 'finished_product__unit',
    ).prefetch_related('items__raw_material__unit', 'items__unit')
    response_key = 'production_order'
    search_fields = ['order_number', 'bom__bom_code', 'bom__name', 'finished_product__name', 'finished_product__sku', 'notes']
    ordering = ['-order_date', '-pk']

    def get_serializer_class(self):
        return ProductionOrderCreateSerializer if self.request.method == 'POST' else ProductionOrderSerializer

    def perform_create(self, serializer):
        if not has_role_permissions(self.request.user, ('raw_material.add_productionmaterialline',)):
            raise PermissionDenied('You do not have permission to add production material lines.')
        super().perform_create(serializer)


class ProductionOrderListAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseListAPIView):
    serializer_class = ProductionOrderSerializer
    queryset = ProductionOrderListCreateAPIView.queryset
    search_fields = ProductionOrderListCreateAPIView.search_fields
    ordering = ProductionOrderListCreateAPIView.ordering


class ProductionOrderDetailAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseDetailAPIView):
    serializer_class = ProductionOrderDetailSerializer
    queryset = ProductionOrderListCreateAPIView.queryset

    def get_serializer_class(self):
        return ProductionOrderCreateSerializer if self.request.method in ('PUT', 'PATCH') else ProductionOrderDetailSerializer

    def perform_destroy(self, instance):
        try:
            delete_production_order(instance, self.request)
        except ProtectedError as exc:
            raise RecordInUse() from exc


class ProductionOrderUpdateAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseUpdateAPIView):
    serializer_class = ProductionOrderCreateSerializer
    queryset = ProductionOrderListCreateAPIView.queryset


class ProductionLineQuerysetMixin(ParentFilterQuerysetMixin):
    search_fields = ['production_order__order_number', 'raw_material__name', 'raw_material__sku']
    ordering = ['production_order_id', 'line_number', 'pk']
    filter_serializer_class = ProductionLineFilterSerializer
    filter_param = 'production_order'


class ProductionMaterialLineListCreateAPIView(
    ProductionConcurrencyMixin, ProductionLineQuerysetMixin, WarehouseScopeAPIMixin, BaseListCreateAPIView,
):
    warehouse_lookup = 'production_order__warehouse_id'
    serializer_class = ProductionMaterialLineSerializer
    queryset = ProductionMaterialLine.objects.select_related('production_order', 'raw_material__unit', 'unit')
    response_key = 'production_material_line'


class ProductionMaterialLineListAPIView(
    ProductionConcurrencyMixin, ProductionLineQuerysetMixin, WarehouseScopeAPIMixin, BaseListAPIView,
):
    warehouse_lookup = 'production_order__warehouse_id'
    serializer_class = ProductionMaterialLineSerializer
    queryset = ProductionMaterialLineListCreateAPIView.queryset


class ProductionMaterialLineDetailAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseDetailAPIView):
    warehouse_lookup = 'production_order__warehouse_id'
    serializer_class = ProductionMaterialLineSerializer
    queryset = ProductionMaterialLineListCreateAPIView.queryset

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_production_order(instance.production_order_id, self.request.user)
        super().perform_destroy(instance)


class ProductionMaterialLineUpdateAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseUpdateAPIView):
    warehouse_lookup = 'production_order__warehouse_id'
    serializer_class = ProductionMaterialLineSerializer
    queryset = ProductionMaterialLineListCreateAPIView.queryset


@method_decorator(never_cache, name='dispatch')
class ProductionCompleteAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, GenericAPIView):
    required_permissions = ('raw_material.change_productionorder',)
    serializer_class = ProductionCompleteSerializer
    http_method_names = ['post', 'options']

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        order, completed_now = complete_production(
            request.user,
            data['production_order_id'],
            actual_good_qty=data.get('actual_good_qty'),
            materials=data.get('materials'),
        )
        return Response({
            'message': 'Production completed and stock updated.' if completed_now
            else 'Production order was already completed. Stock was not updated again.',
            'completed_now': completed_now,
            'production_order': ProductionOrderDetailSerializer(order, context=self.get_serializer_context()).data,
        })


@method_decorator(never_cache, name='dispatch')
class ProductionOrderOptionsAPIView(ProductionConcurrencyMixin, WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = PRODUCTION_ADD
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(production_order_form_options(request.user, request.warehouse_scope))


class ProductionOrderEditOptionsAPIView(ProductionOrderOptionsAPIView):
    required_permissions = (
        'raw_material.view_productionorder', 'raw_material.change_productionorder',
        'raw_material.view_productionmaterialline',
    )
