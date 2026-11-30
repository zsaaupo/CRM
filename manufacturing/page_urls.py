from django.urls import path

from .page_views import (
    BOMCreatePageView, BOMDetailPageView, BOMEditPageView, BOMListPageView,
    ProductionOrderCreatePageView, ProductionOrderDetailPageView, ProductionOrderEditPageView,
    ProductionOrderListPageView,
)


app_name = 'manufacturing_pages'

urlpatterns = [
    path('boms/', BOMListPageView.as_view(), name='bom-list'),
    path('boms/add/', BOMCreatePageView.as_view(), name='create-bom'),
    path('boms/<int:pk>/', BOMDetailPageView.as_view(), name='bom-detail'),
    path('boms/<int:pk>/edit/', BOMEditPageView.as_view(), name='edit-bom'),
    path('production-orders/', ProductionOrderListPageView.as_view(), name='production-list'),
    path('production-orders/add/', ProductionOrderCreatePageView.as_view(), name='create-production'),
    path('production-orders/<int:pk>/', ProductionOrderDetailPageView.as_view(), name='production-detail'),
    path('production-orders/<int:pk>/edit/', ProductionOrderEditPageView.as_view(), name='edit-production'),
]
