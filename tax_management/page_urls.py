from django.urls import path

from . import page_views as views


app_name = 'tax_pages'

urlpatterns = [
    path('', views.TaxHomePage.as_view(), name='home'),
    path('documents/', views.DocumentsPage.as_view(), name='documents'),
    path('documents/<int:pk>/', views.DocumentPage.as_view(), name='document'),
    path('documents/<int:pk>/pdf/', views.DocumentPDFPage.as_view(), name='document-pdf'),
    path('supplier-invoices/', views.SupplierInvoicePage.as_view(), name='supplier-invoices'),
    path('supplier-invoices/<int:pk>/', views.SupplierInvoicePage.as_view(), name='supplier-invoice'),
    path('registrations/<int:pk>/activate/', views.RegistrationActivationPage.as_view(), name='activate'),
    path('periods/<int:pk>/', views.PeriodPage.as_view(), name='period'),
    path('periods/<int:pk>/export/', views.PeriodExportPage.as_view(), name='period-export'),
    path('<slug:resource>/', views.ResourcePage.as_view(), name='resource'),
]
