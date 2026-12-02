from django.urls import path

from .page_views import (
    LogoSettingsPageView, MailSettingsPageView, SmsGatewaySettingsPageView, PaymentGatewaysPageView, PaymentReviewPageView, PaymentScopesPageView,
    TradeStatusAddPageView, TradeStatusEditPageView, TradeStatusListPageView,
)


app_name = 'common_pages'

urlpatterns = [
    path('payment-gateways/', PaymentGatewaysPageView.as_view(), name='payment-gateways'),
    path('payment-scopes/', PaymentScopesPageView.as_view(), name='payment-scopes'),
    path('payment-review/', PaymentReviewPageView.as_view(), name='payment-review'),
    path('logo/', LogoSettingsPageView.as_view(), name='logo-settings'),
    path('mail-settings/', MailSettingsPageView.as_view(), name='mail-settings'),
    path('sms-gateways/', SmsGatewaySettingsPageView.as_view(), name='sms-gateways'),
    path('trade-statuses/', TradeStatusListPageView.as_view(), name='trade-status-list'),
    path('trade-statuses/add/', TradeStatusAddPageView.as_view(), name='add-trade-status'),
    path('trade-statuses/<int:pk>/edit/', TradeStatusEditPageView.as_view(), name='edit-trade-status'),
]
