from django.urls import path

from .analytics_catalog import ANALYTICS_REPORTS
from .page_views import AnalyticsReportPage, ReportIndexPage


app_name = 'report_pages'

urlpatterns = [
    path('', ReportIndexPage.as_view(), name='index'),
    *[path(f'{key}/', AnalyticsReportPage.as_view(report_key=key), name=key) for key in ANALYTICS_REPORTS],
]
