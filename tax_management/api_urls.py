from django.urls import path

from . import api_views as views


app_name = 'tax_management'

urlpatterns = [
    path('documents/', views.DocumentListAPIView.as_view(), name='documents'),
    path('documents/<int:pk>/', views.DocumentDetailAPIView.as_view(), name='document'),
    path('documents/<int:pk>/credit/', views.CreditAPIView.as_view(), name='credit'),
    path('supplier-invoices/<int:pk>/', views.SupplierInvoiceAPIView.as_view(), name='supplier-invoice'),
    path('registrations/<int:pk>/activate/', views.ActivateAPIView.as_view(), name='activate'),
    path('periods/<int:pk>/', views.PeriodAPIView.as_view(), name='period'),
    path('periods/<int:pk>/<slug:action>/', views.PeriodAPIView.as_view(), name='period-action'),
    path('<slug:resource>/', views.ResourceAPIView.as_view(), name='resource'),
]
