from io import BytesIO

from django.http import FileResponse, Http404
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from rest_framework import serializers
from rest_framework.generics import ListAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from warehouse.scope import WarehouseScopeAPIMixin

from .serializers import ReorderLevelSerializer
from .services.branding import (
    CHANGE_LOGO, VIEW_LOGO, current_logo_revision, logo_png, logo_url, normalize_logo, set_logo, sidebar_logo_png,
)
from .services.reorder import (
    PRODUCT_ALERT_PERMISSIONS, PRODUCT_REORDER_EDIT_PERMISSIONS, product_reorder_level, reorder_alert_queryset,
    update_product_reorder_level,
)
from .views import BaseAPIMixin, BasePagination


# Branding API

class LogoUploadSerializer(serializers.Serializer):
    logo = serializers.FileField()

    def validate_logo(self, upload):
        return normalize_logo(upload)


def logo_response(revision):
    return Response({'logo_url': logo_url(revision), 'sidebar_logo_url': logo_url(revision, sidebar=True),
                     'is_custom': revision is not None})


@method_decorator(never_cache, name='dispatch')
class LogoSettingsAPIView(BaseAPIMixin, APIView):
    required_permissions = {'GET': (VIEW_LOGO,), 'PATCH': CHANGE_LOGO, 'DELETE': CHANGE_LOGO}
    parser_classes = [MultiPartParser]
    http_method_names = ['get', 'head', 'patch', 'delete', 'options']

    def get(self, request):
        return logo_response(current_logo_revision())

    def patch(self, request):
        serializer = LogoUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return logo_response(set_logo(request.user, serializer.validated_data['logo']))

    def delete(self, request):
        return logo_response(set_logo(request.user))


@require_safe
def logo_image(request, revision, sidebar=False):
    image = logo_png(revision)
    if not image:
        raise Http404('Logo image not found.')
    if sidebar:
        image = sidebar_logo_png(image)
    return FileResponse(BytesIO(image), content_type='image/png', headers={
        'Cache-Control': 'public, max-age=31536000, immutable', 'X-Content-Type-Options': 'nosniff',
    })


# Reorder APIs

@method_decorator(never_cache, name='dispatch')
class ProductReorderLevelAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = {
        'GET': PRODUCT_ALERT_PERMISSIONS,
        'PUT': PRODUCT_REORDER_EDIT_PERMISSIONS,
    }
    http_method_names = ['get', 'head', 'options', 'put']

    def get(self, request, pk, warehouse_id):
        level = product_reorder_level(pk, warehouse_id, request.warehouse_scope)
        return Response(ReorderLevelSerializer({'reorder_level': level}).data)

    def put(self, request, pk, warehouse_id):
        level = update_product_reorder_level(request.user, pk, warehouse_id, request.data)
        return Response(ReorderLevelSerializer({'reorder_level': level}).data)


class ReorderAlertSerializer(serializers.Serializer):
    item_type = serializers.CharField()
    product_id = serializers.IntegerField()
    warehouse_id = serializers.IntegerField()
    name = serializers.CharField()
    sku = serializers.CharField()
    warehouse_name = serializers.CharField()
    unit_code = serializers.CharField()
    quantity = serializers.DecimalField(source='on_hand', max_digits=18, decimal_places=6)
    reorder_level = serializers.DecimalField(max_digits=18, decimal_places=6)
    detail_url = serializers.SerializerMethodField()

    def get_detail_url(self, row):
        route = ('raw_material_pages:material-detail' if row['item_type'] == 'raw_material'
                 else 'inventory_pages:product-detail')
        return reverse(route, args=[row['product_id']])


@method_decorator(never_cache, name='dispatch')
class ReorderAlertListAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ReorderAlertSerializer
    pagination_class = BasePagination
    http_method_names = ['get', 'head', 'options']

    def get_queryset(self):
        return reorder_alert_queryset(self.request.user, self.request.warehouse_scope)
