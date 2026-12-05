from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from account.page_views import DashboardPageView
from raw_material.api_urls import production_urlpatterns as production_api_urls
from raw_material.page_urls import production_urlpatterns as production_page_urls

urlpatterns = [
    path('', RedirectView.as_view(pattern_name='dashboard', permanent=False), name='home'),
    path('dashboard/', DashboardPageView.as_view(), name='dashboard'),
    path('admin/', admin.site.urls),
    path('account/api/', include('account.api_urls')),
    path('inventory/api/', include('inventory.api_urls')),
    path('raw-material/api/', include('raw_material.api_urls')),
    # Keep existing client URLs pointed at the same handlers.
    path('manufacturing/api/', include((production_api_urls, 'manufacturing'))),
    path('warehouse/api/', include('warehouse.api_urls')),
    path('purchase/api/', include('purchase.api_urls')),
    path('sale/api/', include('sale.api_urls')),
    path('people/api/', include('people.api_urls')),
    path('hrm/api/', include('hrm.api_urls')),
    path('accounting/api/', include('accounting.api_urls')),
    path('tax/api/', include('tax_management.api_urls')),
    path('common/api/', include('common.api_urls')),
    path('report/api/', include('report.urls')),
    path('reports/', include('report.page_urls')),
    path('tasks/api/', include('task_management.api_urls')),
    path('tasks/', include('task_management.page_urls')),
    path('inventory/', include('inventory.page_urls')),
    path('raw-material/', include('raw_material.page_urls')),
    path('manufacturing/', include((production_page_urls, 'manufacturing_pages'))),
    path('warehouse/', include('warehouse.page_urls')),
    path('purchase/', include('purchase.page_urls')),
    path('sale/', include('sale.page_urls')),
    path('people/', include('people.page_urls')),
    path('hrm/', include('hrm.page_urls')),
    path('accounting/', include('accounting.page_urls')),
    path('tax/', include('tax_management.page_urls')),
    path('settings/', include('common.page_urls')),
    path('audit-log/', include('audit_log.urls')),
    path('account/', include('account.page_urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
