from django.urls import path

from .api_views import (
    BOMComponentDetailAPIView, BOMComponentListAPIView, BOMComponentListCreateAPIView, BOMComponentUpdateAPIView,
    BOMDetailAPIView, BOMEditOptionsAPIView, BOMListAPIView, BOMListCreateAPIView, BOMOptionsAPIView,
    BOMPreviewAPIView, BOMUpdateAPIView,
    ProductionCompleteAPIView, ProductionMaterialLineDetailAPIView, ProductionMaterialLineListAPIView,
    ProductionMaterialLineListCreateAPIView, ProductionMaterialLineUpdateAPIView,
    ProductionOrderDetailAPIView, ProductionOrderEditOptionsAPIView, ProductionOrderListAPIView,
    ProductionOrderListCreateAPIView, ProductionOrderOptionsAPIView, ProductionOrderUpdateAPIView,
    RawMaterialDetailAPIView, RawMaterialEditOptionsAPIView, RawMaterialListAPIView, RawMaterialListCreateAPIView,
    RawMaterialOptionsAPIView, RawMaterialUpdateAPIView,
)


production_urlpatterns = [
    path('boms/options/', BOMOptionsAPIView.as_view(), name='bom-options'),
    path('boms/edit-options/', BOMEditOptionsAPIView.as_view(), name='bom-edit-options'),
    path('boms/preview/', BOMPreviewAPIView.as_view(), name='bom-preview'),
    path('boms/', BOMListCreateAPIView.as_view(), name='bom-list'),
    path('boms/list/', BOMListAPIView.as_view(), name='bom-list-view'),
    path('boms/<int:pk>/', BOMDetailAPIView.as_view(), name='bom-detail'),
    path('boms/<int:pk>/update/', BOMUpdateAPIView.as_view(), name='bom-update'),
    path('bom-components/', BOMComponentListCreateAPIView.as_view(), name='bom-component-list'),
    path('bom-components/list/', BOMComponentListAPIView.as_view(), name='bom-component-list-view'),
    path('bom-components/<int:pk>/', BOMComponentDetailAPIView.as_view(), name='bom-component-detail'),
    path('bom-components/<int:pk>/update/', BOMComponentUpdateAPIView.as_view(), name='bom-component-update'),
    path('production-orders/options/', ProductionOrderOptionsAPIView.as_view(), name='production-options'),
    path('production-orders/edit-options/', ProductionOrderEditOptionsAPIView.as_view(), name='production-edit-options'),
    path('production-orders/complete/', ProductionCompleteAPIView.as_view(), name='production-complete'),
    path('production-orders/', ProductionOrderListCreateAPIView.as_view(), name='production-list'),
    path('production-orders/list/', ProductionOrderListAPIView.as_view(), name='production-list-view'),
    path('production-orders/<int:pk>/', ProductionOrderDetailAPIView.as_view(), name='production-detail'),
    path('production-orders/<int:pk>/update/', ProductionOrderUpdateAPIView.as_view(), name='production-update'),
    path('production-lines/', ProductionMaterialLineListCreateAPIView.as_view(), name='production-line-list'),
    path('production-lines/list/', ProductionMaterialLineListAPIView.as_view(), name='production-line-list-view'),
    path('production-lines/<int:pk>/', ProductionMaterialLineDetailAPIView.as_view(), name='production-line-detail'),
    path('production-lines/<int:pk>/update/', ProductionMaterialLineUpdateAPIView.as_view(), name='production-line-update'),
]

app_name = 'raw_material'

urlpatterns = [
    path('materials/', RawMaterialListCreateAPIView.as_view(), name='material-list'),
    path('materials/list/', RawMaterialListAPIView.as_view(), name='material-list-view'),
    path('materials/options/', RawMaterialOptionsAPIView.as_view(), name='material-options'),
    path('materials/<int:pk>/', RawMaterialDetailAPIView.as_view(), name='material-detail'),
    path('materials/<int:pk>/update/', RawMaterialUpdateAPIView.as_view(), name='material-update'),
    path('materials/<int:pk>/options/', RawMaterialEditOptionsAPIView.as_view(), name='material-edit-options'),
] + production_urlpatterns
