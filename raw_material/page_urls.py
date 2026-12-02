from django.urls import path

from .page_views import (
    BOMCreatePageView, BOMDetailPageView, BOMEditPageView, BOMListPageView,
    ProductionOrderCreatePageView, ProductionOrderDetailPageView, ProductionOrderEditPageView,
    ProductionOrderListPageView, RawMaterialCreatePageView, RawMaterialDetailPageView, RawMaterialEditPageView,
    RawMaterialListPageView,
)


production_urlpatterns = [
    path('boms/', BOMListPageView.as_view(), name='bom-list'),
    path('boms/add/', BOMCreatePageView.as_view(), name='create-bom'),
    path('boms/<int:pk>/', BOMDetailPageView.as_view(), name='bom-detail'),
    path('boms/<int:pk>/edit/', BOMEditPageView.as_view(), name='edit-bom'),
    path('production-orders/', ProductionOrderListPageView.as_view(), name='production-list'),
    path('production-orders/add/', ProductionOrderCreatePageView.as_view(), name='create-production'),
    path('production-orders/<int:pk>/', ProductionOrderDetailPageView.as_view(), name='production-detail'),
    path('production-orders/<int:pk>/edit/', ProductionOrderEditPageView.as_view(), name='edit-production'),
]

app_name = 'raw_material_pages'

urlpatterns = [
    path('materials/', RawMaterialListPageView.as_view(), name='material-list'),
    path('materials/add/', RawMaterialCreatePageView.as_view(), name='add-material'),
    path('materials/<int:pk>/', RawMaterialDetailPageView.as_view(), name='material-detail'),
    path('materials/<int:pk>/edit/', RawMaterialEditPageView.as_view(), name='edit-material'),
] + production_urlpatterns
