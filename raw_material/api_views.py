from django.conf import settings
from django.db import OperationalError, transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import GenericAPIView, get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from account.permissions import has_role_permissions
from common.models import ProductStatus
from common.services.reorder_queries import with_on_hand
from common.views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, RecordInUse,
)
from inventory.models import RAW_MATERIAL_TYPE, Currency, Product, ProductCategory, UnitOfMeasure
from people.models import Party
from warehouse.models import Stock, WareHouse
from warehouse.scope import (
    WarehouseScopeAPIMixin, check_warehouse, scoped_queryset, warehouse_scope, warehouse_scope_options,
)

from .models import BillOfMaterials, BOMComponent, ProductionMaterialLine, ProductionOrder, RawMaterial
from .permissions import BOM_ADD, BOM_VIEW, PRODUCTION_ADD
from .serializers import (
    BOMComponentFilterSerializer, BOMComponentSerializer, BOMPreviewSerializer,
    BillOfMaterialsCreateSerializer, BillOfMaterialsDetailSerializer, BillOfMaterialsSerializer,
    ProductionCompleteSerializer, ProductionLineFilterSerializer, ProductionMaterialLineSerializer,
    ProductionOrderCreateSerializer, ProductionOrderDetailSerializer, ProductionOrderSerializer,
    RawMaterialDetailSerializer, RawMaterialSerializer,
)
from .services import (
    ProductionBusy, calculate_bom_requirements, complete_production, delete_bom,
    delete_production_order, lock_production_order, lock_raw_material,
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


def choices(queryset, *, use_code=False, show_code=False):
    if use_code or show_code:
        rows = queryset.order_by('name', 'pk').values('id', 'name', 'code')
    else:
        rows = queryset.order_by('name', 'pk').values('id', 'name')
    return [{'value': row['code'] if use_code else row['id'],
             'label': f"{row['name']} ({row['code']})" if show_code and row['code'] else row['name']} for row in rows]


@method_decorator(never_cache, name='dispatch')
class RawMaterialOptionsAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = ('raw_material.add_rawmaterial',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request, pk=None):
        scope = request.warehouse_scope
        warehouses = WareHouse.objects.filter(is_active=True)
        if pk is None:
            suppliers = Party.objects.filter(is_supplier=True)
        else:
            material = get_object_or_404(scoped_queryset(RawMaterial.objects.select_related('product'), scope), pk=pk)
            warehouses = WareHouse.objects.filter(Q(is_active=True) | Q(pk=material.warehouse_id))
            suppliers = Party.all_objects.filter(Q(is_deleted=False, is_supplier=True) | Q(pk=material.product.supplier_id))
        return Response({
            'warehouse': choices(scoped_queryset(warehouses, scope, 'pk'), show_code=True),
            'warehouse_scope': warehouse_scope_options(request.user),
            'status': choices(ProductStatus.objects.all(), use_code=True),
            'category': choices(ProductCategory.objects.all()),
            'unit': choices(UnitOfMeasure.objects.all(), show_code=True),
            'currency': choices(Currency.objects.all(), use_code=True, show_code=True),
            'supplier': choices(suppliers, show_code=True),
            'base_currency': settings.INVENTORY_BASE_CURRENCY,
        })


class RawMaterialEditOptionsAPIView(RawMaterialOptionsAPIView):
    required_permissions = ('raw_material.view_rawmaterial', 'raw_material.change_rawmaterial')


def eligible_finished_products():
    return Product.objects.regular_products().filter(
        is_in_house_production=True, variants__isnull=True,
    ).select_related('unit').order_by('name', 'pk')


def raw_material_catalog_options():
    materials = list(
        Product.objects.filter(product_type_id=RAW_MATERIAL_TYPE)
        .select_related('unit', 'unit__base_unit')
        .order_by('name', 'pk')
    )
    units = list(UnitOfMeasure.objects.filter(is_active=True).select_related('base_unit').order_by('name', 'pk'))
    result = []
    for material in materials:
        compatible = [
            {'value': unit.pk, 'label': f'{unit.name} ({unit.code})', 'code': unit.code,
             'factor': str(unit.conversion_factor), 'root_id': unit.root_unit_id}
            for unit in units if unit.is_compatible_with(material.unit)
        ]
        result.append({
            'value': material.pk,
            'label': f'{material.sku} — {material.name}',
            'sku': material.sku,
            'name': material.name,
            'unit': material.unit_id,
            'unit_label': f'{material.unit.name} ({material.unit.code})',
            'unit_code': material.unit.code,
            'compatible_units': compatible,
        })
    return result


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


class BOMComponentQuerysetMixin:
    search_fields = ['bom__bom_code', 'bom__name', 'raw_material__name', 'raw_material__sku']
    ordering = ['bom_id', 'line_number', 'pk']

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = BOMComponentFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        bom_id = filters.validated_data.get('bom')
        return queryset.filter(bom_id=bom_id) if bom_id is not None else queryset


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
        return Response({
            'finished_product': [
                {
                    'value': row.pk,
                    'label': f'{row.sku} — {row.name}',
                    'unit_code': row.unit.code,
                }
                for row in eligible_finished_products()
            ],
            'raw_material': raw_material_catalog_options(),
            'quantity_basis': [
                {'value': value, 'label': label}
                for value, label in BOMComponent.QuantityBasis.choices
            ],
        })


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
        bom = serializer.validated_data['bom']
        output_qty = serializer.validated_data['output_qty']
        warehouse_id = serializer.validated_data.get('warehouse')
        if warehouse_id is not None:
            scope = warehouse_scope(self.request.user)
            check_warehouse(scope, warehouse_id)
        return Response(calculate_bom_requirements(bom, output_qty, warehouse_id=warehouse_id))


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


class ProductionLineQuerysetMixin:
    search_fields = ['production_order__order_number', 'raw_material__name', 'raw_material__sku']
    ordering = ['production_order_id', 'line_number', 'pk']

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = ProductionLineFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        order_id = filters.validated_data.get('production_order')
        return queryset.filter(production_order_id=order_id) if order_id is not None else queryset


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
        scope = request.warehouse_scope
        warehouses = list(scoped_queryset(WareHouse.objects.filter(is_active=True), scope, 'pk').order_by('name', 'pk'))
        boms = list(
            BillOfMaterials.objects.filter(is_active=True)
            .select_related('finished_product', 'finished_product__unit')
            .prefetch_related('components__raw_material__unit', 'components__unit')
            .order_by('name', 'pk')
        )
        stock_rows = list(
            Stock.objects.filter(warehouse_id__in=[wh.pk for wh in warehouses])
            .values('warehouse_id', 'product_id', 'quantity')
        )
        stock_map = {f'{row["warehouse_id"]}:{row["product_id"]}': str(row['quantity']) for row in stock_rows}
        return Response({
            'warehouse_scope': warehouse_scope_options(request.user),
            'warehouse': [{'value': wh.pk, 'label': str(wh)} for wh in warehouses],
            'bom': [
                {
                    'value': bom.pk,
                    'label': f'{bom.bom_code} — {bom.name} ({bom.finished_product.sku} · {bom.finished_product.name})',
                    'finished_product': bom.finished_product_id,
                    'finished_product_label': f'{bom.finished_product.sku} — {bom.finished_product.name}',
                    'finished_product_unit': bom.finished_product.unit.code,
                    'base_output_qty': str(bom.base_output_qty),
                }
                for bom in boms
            ],
            'raw_material': raw_material_catalog_options(),
            'stock_map': stock_map,
        })


class ProductionOrderEditOptionsAPIView(ProductionOrderOptionsAPIView):
    required_permissions = (
        'raw_material.view_productionorder', 'raw_material.change_productionorder',
        'raw_material.view_productionmaterialline',
    )
