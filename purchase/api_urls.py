from django.urls import path

from .api_views import (
    PurchaseEditOptionsAPIView, PurchaseImportOptionsAPIView, PurchaseOptionsAPIView, PurchaseOrderDetailAPIView,
    PurchaseOrderImportAPIView, PurchaseOrderItemDetailAPIView, PurchaseOrderItemListAPIView,
    PurchaseOrderItemListCreateAPIView, PurchaseOrderItemUpdateAPIView, PurchaseOrderListAPIView,
    PurchaseOrderListCreateAPIView, PurchaseOrderUpdateAPIView, PurchaseReceiveAPIView,
    PurchaseReturnCompleteAPIView, PurchaseReturnDetailAPIView, PurchaseReturnListAPIView,
    PurchaseReturnListCreateAPIView, PurchaseReturnOptionsAPIView, PurchaseReturnUpdateAPIView,
    RawMaterialPurchaseAPIView,
)


app_name = 'purchase'

urlpatterns = [
    path('purchase-orders/options/', PurchaseOptionsAPIView.as_view(), name='purchase-options'),
    path('purchase-orders/edit-options/', PurchaseEditOptionsAPIView.as_view(), name='purchase-edit-options'),
    path('purchase-orders/import/', PurchaseOrderImportAPIView.as_view(), name='purchase-order-import'),
    path('purchase-orders/import/options/', PurchaseImportOptionsAPIView.as_view(), name='purchase-import-options'),
    path('purchase-orders/receive/', PurchaseReceiveAPIView.as_view(), name='purchase-order-receive'),
    path('purchase-orders/raw-material-receipt/', RawMaterialPurchaseAPIView.as_view(), name='raw-material-receipt'),
    path('purchase-orders/', PurchaseOrderListCreateAPIView.as_view(), name='purchase-order-list'),
    path('purchase-orders/list/', PurchaseOrderListAPIView.as_view(), name='purchase-order-list-view'),
    path('purchase-orders/<int:pk>/', PurchaseOrderDetailAPIView.as_view(), name='purchase-order-detail'),
    path('purchase-orders/<int:pk>/update/', PurchaseOrderUpdateAPIView.as_view(), name='purchase-order-update'),
    path('purchase-order-items/', PurchaseOrderItemListCreateAPIView.as_view(), name='purchase-order-item-list'),
    path('purchase-order-items/list/', PurchaseOrderItemListAPIView.as_view(), name='purchase-order-item-list-view'),
    path('purchase-order-items/<int:pk>/', PurchaseOrderItemDetailAPIView.as_view(), name='purchase-order-item-detail'),
    path('purchase-order-items/<int:pk>/update/', PurchaseOrderItemUpdateAPIView.as_view(), name='purchase-order-item-update'),
    path('purchase-returns/', PurchaseReturnListCreateAPIView.as_view(), name='purchase-return-list'),
    path('purchase-returns/list/', PurchaseReturnListAPIView.as_view(), name='purchase-return-list-view'),
    path('purchase-returns/options/', PurchaseReturnOptionsAPIView.as_view(), name='purchase-return-options'),
    path('purchase-returns/complete/', PurchaseReturnCompleteAPIView.as_view(), name='purchase-return-complete'),
    path('purchase-returns/<int:pk>/', PurchaseReturnDetailAPIView.as_view(), name='purchase-return-detail'),
    path('purchase-returns/<int:pk>/update/', PurchaseReturnUpdateAPIView.as_view(), name='purchase-return-update'),
    path('purchase-returns/<int:pk>/options/', PurchaseReturnOptionsAPIView.as_view(), name='purchase-return-edit-options'),
]
