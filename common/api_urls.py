from django.urls import path

from .api_view import (
    LogoSettingsAPIView, MailSettingsAPIView, SmsGatewaySettingsAPIView, PaymentGatewaySettingsAPIView, PaymentPayoutAPIView,
    PaymentReviewAPIView, PaymentScopeAPIView, POSGatewayAPIView, POSGatewayAttemptAPIView, ReorderAlertListAPIView,
    gateway_ipn, gateway_return, logo_image,
)
from .api_views import (
    TradeStatusDetailAPIView, TradeStatusListAPIView, TradeStatusListCreateAPIView, TradeStatusUpdateAPIView,
)
from .services.code import generate_code_api


app_name = 'common'

urlpatterns = [
    path('payment-gateways/', PaymentGatewaySettingsAPIView.as_view(), name='payment-gateways'),
    path('payment-scopes/', PaymentScopeAPIView.as_view(http_method_names=['get', 'head', 'options', 'post']),
         name='payment-scopes'),
    path('payment-scopes/<slug:code>/', PaymentScopeAPIView.as_view(http_method_names=['patch', 'options']),
         name='payment-scope'),
    path('gateway-payments/pos/', POSGatewayAPIView.as_view(), name='gateway-pos'),
    path('gateway-payments/pos/<uuid:pk>/', POSGatewayAttemptAPIView.as_view(), name='gateway-pos-attempt'),
    path('gateway-payments/return/<uuid:pk>/', gateway_return, name='gateway-return'),
    path('gateway-payments/ipn/<uuid:pk>/', gateway_ipn, name='gateway-ipn'),
    path('gateway-payments/review/', PaymentReviewAPIView.as_view(http_method_names=['get']), name='payment-review'),
    path('gateway-payments/review/payouts/', PaymentPayoutAPIView.as_view(), name='payment-review-payout'),
    path('gateway-payments/review/<uuid:pk>/refresh/', PaymentReviewAPIView.as_view(http_method_names=['post']),
         {'action': 'refresh'}, name='payment-review-refresh'),
    path('gateway-payments/review/<uuid:pk>/refund/', PaymentReviewAPIView.as_view(http_method_names=['post']),
         {'action': 'refund'}, name='payment-review-refund'),
    path('logo/', LogoSettingsAPIView.as_view(), name='logo-settings'),
    path('mail-settings/', MailSettingsAPIView.as_view(), name='mail-settings'),
    path('sms-gateways/', SmsGatewaySettingsAPIView.as_view(), name='sms-gateways'),
    path('logo/image/<uuid:revision>/', logo_image, name='logo-image'),
    path('logo/image/<uuid:revision>/sidebar/', logo_image, {'sidebar': True}, name='sidebar-logo-image'),
    path('codes/generate/', generate_code_api, name='generate-code'),
    path('reorder-alerts/', ReorderAlertListAPIView.as_view(), name='reorder-alert-list'),
    path('trade-statuses/', TradeStatusListCreateAPIView.as_view(), name='trade-status-list'),
    path('trade-statuses/list/', TradeStatusListAPIView.as_view(), name='trade-status-list-view'),
    path('trade-statuses/<int:pk>/', TradeStatusDetailAPIView.as_view(), name='trade-status-detail'),
    path('trade-statuses/<int:pk>/update/', TradeStatusUpdateAPIView.as_view(), name='trade-status-update'),
]
