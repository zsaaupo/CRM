from io import BytesIO

from common.models import ProductStatus
from django.http import FileResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.authentication import SessionAuthentication
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView
from rest_framework.response import Response

from account.permissions import HasRequiredPermissions
from common.views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BaseUpdateAPIView, ConcurrencyConflictMixin,
)
from report.rendering import render_pdf
from report.views import PDFRenderer
from .models import RAW_MATERIAL_TYPE, Brand, Currency, Product, ProductCategory, ProductType, UnitOfMeasure
from .serializers import (
    BrandSerializer, CurrencySerializer, PrintBarcodesSerializer, ProductCategorySerializer, ProductCreateSerializer,
    ProductDetailSerializer, ProductSerializer, ProductTypeSerializer, StatusSerializer, UnitOfMeasureSerializer,
)
from .services.services import (
    prepare_barcode_print_document, product_edit_form_options, product_form_options, search_products_for_barcode,
    unit_of_measure_base_options,
)
from .services.variants import VariantConflict


@method_decorator(never_cache, name='dispatch')
class ProductOptionsAPIView(APIView):
    """Minimal reference data for product creation, without catalog management grants."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated, HasRequiredPermissions]
    required_permissions = ('inventory.add_product',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(product_form_options(include_component_cost=request.user.has_perm('inventory.view_product')))


class ProductEditOptionsAPIView(ProductOptionsAPIView):
    required_permissions = ('inventory.view_product', 'inventory.change_product')

    def get(self, request, pk):
        return Response(product_edit_form_options(pk))


class ProductListCreateAPIView(ConcurrencyConflictMixin, BaseListCreateAPIView):
    busy_exception = VariantConflict
    serializer_class = ProductSerializer
    queryset = Product.objects.regular_products().select_related(
        'product_type', 'status', 'category', 'brand', 'unit', 'variant_of', 'currency',
    )
    response_key = 'product'
    search_fields = ['name', 'sku', 'barcode', 'manufacturer', 'manufacturer_part_number']

    def get_serializer_class(self):
        return ProductCreateSerializer if self.request.method == 'POST' else ProductSerializer


class ProductDetailAPIView(ConcurrencyConflictMixin, BaseDetailAPIView):
    busy_exception = VariantConflict
    serializer_class = ProductDetailSerializer
    queryset = Product.objects.regular_products().select_related(
        'product_type', 'status', 'category', 'brand', 'unit', 'supplier', 'variant_of', 'currency',
    )

    def perform_destroy(self, instance):
        if instance.variant_key:
            raise VariantConflict('Remove combinations from the base product’s variant matrix.')
        super().perform_destroy(instance)


class ProductCategoryListCreateAPIView(BaseListCreateAPIView):
    serializer_class = ProductCategorySerializer
    queryset = ProductCategory.objects.all()
    response_key = 'category'
    search_fields = ['name', 'code']


class ProductCategoryDetailAPIView(BaseDetailAPIView):
    serializer_class = ProductCategorySerializer
    queryset = ProductCategory.objects.all()


class BrandListCreateAPIView(BaseListCreateAPIView):
    serializer_class = BrandSerializer
    queryset = Brand.objects.all()
    response_key = 'brand'


class BrandDetailAPIView(BaseDetailAPIView):
    serializer_class = BrandSerializer
    queryset = Brand.objects.all()


class UnitOfMeasureListCreateAPIView(BaseListCreateAPIView):
    serializer_class = UnitOfMeasureSerializer
    queryset = UnitOfMeasure.objects.select_related('base_unit')
    response_key = 'unit'
    search_fields = ['name', 'code']


class UnitOfMeasureDetailAPIView(BaseDetailAPIView):
    serializer_class = UnitOfMeasureSerializer
    queryset = UnitOfMeasure.objects.select_related('base_unit')


@method_decorator(never_cache, name='dispatch')
class UnitOfMeasureOptionsAPIView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated, HasRequiredPermissions]
    required_permissions = ('inventory.view_unitofmeasure',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request, pk=None):
        return Response(unit_of_measure_base_options(pk))


class ProductTypeListCreateAPIView(BaseListCreateAPIView):
    serializer_class = ProductTypeSerializer
    queryset = ProductType.objects.all()
    response_key = 'product_type'
    search_fields = ['name', 'code']


class ProductTypeDetailAPIView(BaseDetailAPIView):
    serializer_class = ProductTypeSerializer
    queryset = ProductType.objects.all()
    protected_codes = ('goods', RAW_MATERIAL_TYPE)


class StatusListCreateAPIView(BaseListCreateAPIView):
    serializer_class = StatusSerializer
    queryset = ProductStatus.objects.all()
    response_key = 'status'
    search_fields = ['name', 'code']


class StatusDetailAPIView(BaseDetailAPIView):
    serializer_class = StatusSerializer
    queryset = ProductStatus.objects.all()
    protected_codes = ('draft',)


class ProductListAPIView(BaseListAPIView):
    serializer_class = ProductSerializer
    queryset = ProductListCreateAPIView.queryset
    search_fields = ['name', 'sku', 'barcode', 'manufacturer', 'manufacturer_part_number']


class ProductCategoryListAPIView(BaseListAPIView):
    serializer_class = ProductCategorySerializer
    queryset = ProductCategory.objects.all()
    search_fields = ['name', 'code']


class BrandListAPIView(BaseListAPIView):
    serializer_class = BrandSerializer
    queryset = Brand.objects.all()


class UnitOfMeasureListAPIView(BaseListAPIView):
    serializer_class = UnitOfMeasureSerializer
    queryset = UnitOfMeasure.objects.all()
    search_fields = ['name', 'code']


class ProductTypeListAPIView(BaseListAPIView):
    serializer_class = ProductTypeSerializer
    queryset = ProductType.objects.all()
    search_fields = ['name', 'code']


class StatusListAPIView(BaseListAPIView):
    serializer_class = StatusSerializer
    queryset = ProductStatus.objects.all()
    search_fields = ['name', 'code']


class CurrencyListCreateAPIView(BaseListCreateAPIView):
    serializer_class = CurrencySerializer
    queryset = Currency.objects.all()
    response_key = 'currency'
    search_fields = ['name', 'code', 'symbol']


class CurrencyListAPIView(BaseListAPIView):
    serializer_class = CurrencySerializer
    queryset = Currency.objects.all()
    search_fields = ['name', 'code', 'symbol']


class CurrencyDetailAPIView(BaseDetailAPIView):
    serializer_class = CurrencySerializer
    queryset = Currency.objects.all()


class ProductUpdateAPIView(ConcurrencyConflictMixin, BaseUpdateAPIView):
    busy_exception = VariantConflict
    serializer_class = ProductSerializer
    queryset = ProductDetailAPIView.queryset


class ProductCategoryUpdateAPIView(BaseUpdateAPIView):
    serializer_class = ProductCategorySerializer
    queryset = ProductCategoryDetailAPIView.queryset


class BrandUpdateAPIView(BaseUpdateAPIView):
    serializer_class = BrandSerializer
    queryset = BrandDetailAPIView.queryset


class UnitOfMeasureUpdateAPIView(BaseUpdateAPIView):
    serializer_class = UnitOfMeasureSerializer
    queryset = UnitOfMeasureDetailAPIView.queryset


class ProductTypeUpdateAPIView(BaseUpdateAPIView):
    serializer_class = ProductTypeSerializer
    queryset = ProductTypeDetailAPIView.queryset


class StatusUpdateAPIView(BaseUpdateAPIView):
    serializer_class = StatusSerializer
    queryset = StatusDetailAPIView.queryset


class CurrencyUpdateAPIView(BaseUpdateAPIView):
    serializer_class = CurrencySerializer
    queryset = CurrencyDetailAPIView.queryset


# ==============================================================================
# Barcode Search & Printing (merged from barcode_views.py)
# ==============================================================================

@method_decorator(never_cache, name='dispatch')
class BarcodeSearchAPIView(BaseAPIMixin, APIView):
    required_permissions = ('inventory.view_product',)
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        return Response(search_products_for_barcode(
            request.query_params.get('q', ''),
            exact=request.query_params.get('exact') == '1',
        ))


@method_decorator(never_cache, name='dispatch')
class PrintBarcodesAPIView(BaseAPIMixin, APIView):
    required_permissions = ('inventory.view_product',)
    http_method_names = ['post', 'options']
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer, PDFRenderer]

    def post(self, request):
        serializer = PrintBarcodesSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        document = prepare_barcode_print_document(serializer.validated_data)
        pdf = render_pdf(document, 'inventory/barcode_pdf.html', stylesheet=None)
        response = FileResponse(BytesIO(pdf), filename='barcode-labels.pdf', content_type='application/pdf')
        response['Cache-Control'] = 'private, no-store, max-age=0'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
