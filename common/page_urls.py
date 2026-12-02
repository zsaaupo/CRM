from django.urls import path

from inventory.custom_field_pages import ProductCustomFieldFormPage, ProductCustomFieldListPage
from sale.page_views import POSSettingsPage
from sale.settings_pages import RewardSettingsPage, SALES_SETTINGS, SalesSettingsPage

from .operations_pages import DatabaseBackupPage, DownloadBackupPage, LanguagePreferencePage, LanguageSettingsPage

from .page_views import (
    LogoSettingsPageView, MailSettingsPageView, SmsGatewaySettingsPageView, PaymentGatewaysPageView, PaymentReviewPageView, PaymentScopesPageView,
    TradeStatusAddPageView, TradeStatusEditPageView, TradeStatusListPageView,
)
from .sms_pages import (
    CreateSmsPage, SmsCustomerSearchPage, SmsDispatchPage, SmsTemplateDeletePage, SmsTemplateFormPage, SmsTemplateListPage,
)


app_name = 'common_pages'

urlpatterns = [
    *(route for key in SALES_SETTINGS for route in (
        path(f'{key}/', SalesSettingsPage.as_view(resource=key), name=key),
        path(f'{key}/add/', SalesSettingsPage.as_view(resource=key, mode='add'), name=f'{key}-add'),
        path(f'{key}/<int:pk>/edit/', SalesSettingsPage.as_view(resource=key, mode='edit'), name=f'{key}-edit'),
    )),
    path('reward-points/', RewardSettingsPage.as_view(), name='reward-points'),
    path('database-backups/', DatabaseBackupPage.as_view(), name='database-backups'),
    path('database-backups/<uuid:pk>/download/', DownloadBackupPage.as_view(), name='download-database-backup'),
    path('languages/', LanguageSettingsPage.as_view(), name='languages'),
    path('language-preference/', LanguagePreferencePage.as_view(), name='language-preference'),
    path('custom-fields/', ProductCustomFieldListPage.as_view(), name='custom-fields'),
    path('custom-fields/add/', ProductCustomFieldFormPage.as_view(), name='add-custom-field'),
    path('custom-fields/<int:pk>/edit/', ProductCustomFieldFormPage.as_view(editing=True), name='edit-custom-field'),
    path('pos/', POSSettingsPage.as_view(), name='pos-settings'),
    path('payment-gateways/', PaymentGatewaysPageView.as_view(), name='payment-gateways'),
    path('payment-scopes/', PaymentScopesPageView.as_view(), name='payment-scopes'),
    path('payment-review/', PaymentReviewPageView.as_view(), name='payment-review'),
    path('logo/', LogoSettingsPageView.as_view(), name='logo-settings'),
    path('mail-settings/', MailSettingsPageView.as_view(), name='mail-settings'),
    path('sms-gateways/', SmsGatewaySettingsPageView.as_view(), name='sms-gateways'),
    path('sms-templates/', SmsTemplateListPage.as_view(), name='sms-templates'),
    path('sms-templates/add/', SmsTemplateFormPage.as_view(), name='add-sms-template'),
    path('sms-templates/<int:pk>/edit/', SmsTemplateFormPage.as_view(editing=True), name='edit-sms-template'),
    path('sms-templates/<int:pk>/delete/', SmsTemplateDeletePage.as_view(), name='delete-sms-template'),
    path('create-sms/', CreateSmsPage.as_view(), name='create-sms'),
    path('create-sms/customers/', SmsCustomerSearchPage.as_view(), name='sms-customer-search'),
    path('create-sms/<uuid:pk>/', SmsDispatchPage.as_view(), name='sms-dispatch'),
    path('trade-statuses/', TradeStatusListPageView.as_view(), name='trade-status-list'),
    path('trade-statuses/add/', TradeStatusAddPageView.as_view(), name='add-trade-status'),
    path('trade-statuses/<int:pk>/edit/', TradeStatusEditPageView.as_view(), name='edit-trade-status'),
]
