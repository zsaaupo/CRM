from django.urls import path

from hrm.payroll_reports import PayslipPDFAPIView
from .analytics_catalog import ANALYTICS_REPORTS
from .page_views import AnalyticsReportPage
from .views import PackingSlipPDFAPIView, PurchasePDFAPIView, QuotationPDFAPIView, SalePDFAPIView, TransferPDFAPIView


app_name = 'report'
urlpatterns = [
    path('purchases/<int:pk>/pdf/', PurchasePDFAPIView.as_view(), name='purchase-pdf'),
    path('sales/<int:pk>/pdf/', SalePDFAPIView.as_view(), name='sale-pdf'),
    path('quotations/<int:pk>/pdf/', QuotationPDFAPIView.as_view(), name='quotation-pdf'),
    path('transfers/<int:pk>/pdf/', TransferPDFAPIView.as_view(), name='transfer-pdf'),
    path('packing-slips/<int:pk>/pdf/', PackingSlipPDFAPIView.as_view(), name='packing-slip-pdf'),
    path('payslips/<int:pk>/pdf/', PayslipPDFAPIView.as_view(), name='payslip-pdf'),
    *[path(f'analytics/{key}/', AnalyticsReportPage.as_view(report_key=key, json_response=True),
           name=f'analytics-{key}') for key in ANALYTICS_REPORTS],
]
