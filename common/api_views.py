from io import BytesIO

from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_safe
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.generics import ListAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from warehouse.scope import WarehouseScopeAPIMixin

from .models import MailSetting, PaymentAttempt, PaymentScope, TradeStatus
from .serializers import (
    GatewayBatchInput, GatewayPayoutInput, GatewayRefundInput, GatewayStartInput, MailSettingInput, PaymentScopeInput,
    ReorderLevelSerializer, SmsGatewaySettingsInput, TradeStatusSerializer,
)
from .services.branding import (
    CHANGE_LOGO, VIEW_LOGO, current_logo_revision, logo_png, logo_url, normalize_logo, set_logo, sidebar_logo_png,
)
from .services.mail_settings import (
    CHANGE_MAIL_SETTINGS, VIEW_MAIL_SETTINGS, get_mail_settings, mail_settings_payload, save_mail_setting,
)
from .services.payment_checkout import (
    POS_PAYMENT_CHANGE, POS_PAYMENT_VIEW, cashier_attempts, finance_attempts, record_verified_refund,
    refresh_attempt, require_pos, start_attempt,
)
from .services.payment_gateways import (
    ADD_SCOPE, CHANGE_GATEWAYS, CHANGE_SCOPE, PROVIDERS, SUPPORTED_SCOPES, VIEW_GATEWAYS, VIEW_SCOPES,
    gateway_settings, pos_gateway_options, save_gateways, save_scope,
)
from .services.payment_payouts import reconcile_payout
from .services.reorder import (
    PRODUCT_ALERT_PERMISSIONS, PRODUCT_REORDER_EDIT_PERMISSIONS, product_reorder_level, reorder_alert_queryset,
    update_product_reorder_level,
)
from .services.sms_gateways import (
    CHANGE_SMS_GATEWAYS, VIEW_SMS_GATEWAYS, get_sms_gateway_settings, save_sms_gateway_setting,
)
from .views import (
    BaseAPIMixin, BaseDetailAPIView, BaseListAPIView, BaseListCreateAPIView, BasePagination, BaseUpdateAPIView,
)


# Trade status APIs

class TradeStatusListCreateAPIView(BaseListCreateAPIView):
    serializer_class = TradeStatusSerializer
    queryset = TradeStatus.objects.all()
    response_key = 'trade_status'
    search_fields = ['name', 'code']


class TradeStatusListAPIView(BaseListAPIView):
    serializer_class = TradeStatusSerializer
    queryset = TradeStatus.objects.all()
    search_fields = ['name', 'code']


class TradeStatusDetailAPIView(BaseDetailAPIView):
    serializer_class = TradeStatusSerializer
    queryset = TradeStatus.objects.all()
    protected_codes = ('draft',)


class TradeStatusUpdateAPIView(BaseUpdateAPIView):
    serializer_class = TradeStatusSerializer
    queryset = TradeStatusDetailAPIView.queryset


# Branding API

class LogoUploadSerializer(serializers.Serializer):
    logo = serializers.FileField()

    def validate_logo(self, upload):
        return normalize_logo(upload)


def logo_response(revision):
    return Response({'logo_url': logo_url(revision), 'sidebar_logo_url': logo_url(revision, sidebar=True),
                     'is_custom': revision is not None})


@method_decorator(never_cache, name='dispatch')
class LogoSettingsAPIView(BaseAPIMixin, APIView):
    required_permissions = {'GET': (VIEW_LOGO,), 'PATCH': CHANGE_LOGO, 'DELETE': CHANGE_LOGO}
    parser_classes = [MultiPartParser]
    http_method_names = ['get', 'head', 'patch', 'delete', 'options']

    def get(self, request):
        return logo_response(current_logo_revision())

    def patch(self, request):
        serializer = LogoUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return logo_response(set_logo(request.user, serializer.validated_data['logo']))

    def delete(self, request):
        return logo_response(set_logo(request.user))


@require_safe
def logo_image(request, revision, sidebar=False):
    image = logo_png(revision)
    if not image:
        raise Http404('Logo image not found.')
    if sidebar:
        image = sidebar_logo_png(image)
    return FileResponse(BytesIO(image), content_type='image/png', headers={
        'Cache-Control': 'public, max-age=31536000, immutable', 'X-Content-Type-Options': 'nosniff',
    })


# Mail and SMS settings APIs

@method_decorator(never_cache, name='dispatch')
class MailSettingsAPIView(BaseAPIMixin, APIView):
    required_permissions = {
        'GET': VIEW_MAIL_SETTINGS,
        'POST': CHANGE_MAIL_SETTINGS,
        'PUT': CHANGE_MAIL_SETTINGS,
        'PATCH': CHANGE_MAIL_SETTINGS,
    }
    http_method_names = ['get', 'head', 'options', 'post', 'put', 'patch']

    def get(self, request):
        return Response(get_mail_settings())

    def _save(self, request, *, partial=False):
        existing = MailSetting.objects.filter(pk=1).first()
        serializer = MailSettingInput(
            data=request.data,
            partial=partial and existing is not None,
            context={'existing': existing},
        )
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        if partial and existing is not None:
            for field in ('mail_host', 'mail_port', 'mail_address', 'mail_from_name', 'username', 'encryption'):
                data.setdefault(field, getattr(existing, field))
        record = save_mail_setting(request.user, data)
        return Response({'message': 'Mail settings saved successfully.', **mail_settings_payload(record)})

    def post(self, request):
        return self._save(request)

    def put(self, request):
        return self._save(request)

    def patch(self, request):
        return self._save(request, partial=True)


@method_decorator(never_cache, name='dispatch')
class SmsGatewaySettingsAPIView(BaseAPIMixin, APIView):
    required_permissions = {'GET': VIEW_SMS_GATEWAYS, 'POST': CHANGE_SMS_GATEWAYS}
    http_method_names = ['get', 'head', 'options', 'post']

    def get(self, request):
        return Response(get_sms_gateway_settings())

    def post(self, request):
        serializer = SmsGatewaySettingsInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        save_sms_gateway_setting(request.user, serializer.validated_data)
        return Response({'message': 'SMS gateway settings saved successfully.', **get_sms_gateway_settings()})


# Payment gateway APIs

@method_decorator(never_cache, name='dispatch')
class PaymentGatewaySettingsAPIView(BaseAPIMixin, APIView):
    required_permissions = {'GET': VIEW_GATEWAYS, 'PUT': CHANGE_GATEWAYS}
    http_method_names = ['get', 'head', 'options', 'put']

    def get(self, request):
        return Response(gateway_settings())

    def put(self, request):
        serializer = GatewayBatchInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        save_gateways(request.user, serializer.validated_data['gateways'])
        return self.get(request)


@method_decorator(never_cache, name='dispatch')
class PaymentScopeAPIView(BaseAPIMixin, APIView):
    required_permissions = {'GET': VIEW_SCOPES, 'POST': ADD_SCOPE, 'PATCH': CHANGE_SCOPE}
    http_method_names = ['get', 'head', 'options', 'post', 'patch']

    def get(self, request):
        return Response({'scopes': list(PaymentScope.objects.values('code', 'name', 'is_active')),
                         'supported': SUPPORTED_SCOPES})

    def post(self, request):
        serializer = PaymentScopeInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        save_scope(request.user, serializer.validated_data)
        return self.get(request)

    def patch(self, request, code):
        get_object_or_404(PaymentScope, pk=code)
        serializer = PaymentScopeInput(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        changes = serializer.validated_data
        if 'code' in changes or not changes:
            raise serializers.ValidationError('Send a display name or enabled status.')
        save_scope(request.user, changes, code=code)
        return self.get(request)


def attempt_data(attempt):
    return {
        'id': attempt.pk, 'ticket': attempt.ticket_id, 'status': attempt.status, 'mode': attempt.mode,
        'amount': str(attempt.amount), 'currency': attempt.currency,
        'provider': PROVIDERS[attempt.gateway_id][0],
        'checkout_url': attempt.checkout_url if attempt.status == PaymentAttempt.Status.PENDING else '',
        'checkout_methods': attempt.checkout_methods if attempt.status == PaymentAttempt.Status.PENDING else [],
        'receipt': attempt.ticket.receipt if attempt.status == PaymentAttempt.Status.COMPLETED else None,
    }


@method_decorator(never_cache, name='dispatch')
class POSGatewayAPIView(APIView):
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post']

    def get(self, request):
        from sale.services.pos import warehouse_for

        scope = require_pos(request.user)
        warehouse_id = serializers.IntegerField(min_value=1).run_validation(request.query_params.get('warehouse'))
        warehouse = warehouse_for(scope, warehouse_id)
        available, reason = pos_gateway_options(warehouse.pk, scope)
        gateways = [{'provider': gateway.pk, 'name': PROVIDERS[gateway.pk][0], 'mode': gateway.mode}
                    for gateway in available]
        if request.query_params.get('include_readiness') == '1':
            return Response({'gateways': gateways, 'unavailable_reason': reason})
        return Response(gateways)

    def post(self, request):
        serializer = GatewayStartInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(attempt_data(start_attempt(request.user, serializer.validated_data)))


@method_decorator(never_cache, name='dispatch')
class POSGatewayAttemptAPIView(APIView):
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post']

    def get(self, request, pk):
        return Response(attempt_data(get_object_or_404(cashier_attempts(request.user), pk=pk)))

    def post(self, request, pk):
        attempt = get_object_or_404(cashier_attempts(request.user), pk=pk)
        return Response(attempt_data(refresh_attempt(attempt)))


@method_decorator(never_cache, name='dispatch')
class PaymentReviewAPIView(BaseAPIMixin, APIView):
    required_permissions = {
        'GET': (POS_PAYMENT_VIEW,), 'POST': (POS_PAYMENT_VIEW, POS_PAYMENT_CHANGE),
    }
    http_method_names = ['get', 'post']

    def get(self, request):
        rows = finance_attempts(request.user).select_related('ticket', 'payout').order_by('-created_at')
        state = serializers.ChoiceField(choices=PaymentAttempt.Status.choices, allow_blank=True).run_validation(
            request.query_params.get('status', ''))
        if state:
            rows = rows.filter(status=state)
        pager = BasePagination()
        page = pager.paginate_queryset(rows, request, view=self)
        return pager.get_paginated_response([{
            'id': attempt.pk, 'provider': PROVIDERS[attempt.gateway_id][0], 'status': attempt.status,
            'mode': attempt.mode, 'amount': str(attempt.amount), 'currency': attempt.currency,
            'provider_net_amount': attempt.provider_net_amount, 'provider_gross_amount': attempt.provider_gross_amount,
            'merchant_reference': attempt.merchant_reference,
            'provider_reference': attempt.provider_reference, 'provider_method': attempt.provider_method,
            'review_reason': attempt.review_reason,
            'sale': attempt.ticket.order_id, 'warehouse': attempt.ticket.warehouse_id, 'created_at': attempt.created_at,
            'payout': attempt.payout.reference if attempt.payout_id else None,
            'clearing_account': attempt.clearing_account_id,
        } for attempt in page])

    def post(self, request, pk, action):
        attempt = get_object_or_404(finance_attempts(request.user), pk=pk)
        if action == 'refresh':
            return Response({'status': refresh_attempt(attempt, retry_review=True).status})
        serializer = GatewayRefundInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        refund = record_verified_refund(
            request.user, attempt, values['reference'], values.get('sales_return'), values.get('statement_amount'))
        return Response({'reference': refund.reference, 'amount': str(refund.amount)})


@method_decorator(never_cache, name='dispatch')
class PaymentPayoutAPIView(BaseAPIMixin, APIView):
    required_permissions = (POS_PAYMENT_VIEW, POS_PAYMENT_CHANGE, 'accounting.view_accounttransfer',
                            'accounting.view_accounttransaction')
    http_method_names = ['post']

    def post(self, request):
        serializer = GatewayPayoutInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        payout = reconcile_payout(request.user, serializer.validated_data)
        return Response({'id': payout.pk, 'reference': payout.reference})


@csrf_exempt
@never_cache
@require_http_methods(['GET', 'POST'])
def gateway_return(request, pk):
    if request.method == 'POST':
        try:
            process_gateway_notice(request, pk)
        except APIException:
            pass  # The cashier can recheck the authoritative status after returning to POS.
        destination = reverse('common:gateway-return', args=[pk])
    elif request.user.is_authenticated:
        destination = reverse('sale_pages:pos') + f'?payment={pk}'
    else:
        return render(request, 'common/gateway_return.html')
    redirect = HttpResponseRedirect(destination)
    redirect.status_code = 303
    return redirect


@csrf_exempt
@never_cache
@require_http_methods(['POST'])
def gateway_ipn(request, pk):
    try:
        process_gateway_notice(request, pk)
    except APIException:
        return HttpResponse(status=503)
    return HttpResponse(status=204)


def process_gateway_notice(request, pk):
    attempt = get_object_or_404(PaymentAttempt, pk=pk, gateway_id='sslcommerz')
    reference = request.POST.get('tran_id', '')
    validation_id = request.POST.get('val_id', '')
    if reference == attempt.merchant_reference and len(validation_id) <= 100:
        refresh_attempt(attempt, validation_id=validation_id)


# Reorder APIs

@method_decorator(never_cache, name='dispatch')
class ProductReorderLevelAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, APIView):
    required_permissions = {
        'GET': PRODUCT_ALERT_PERMISSIONS,
        'PUT': PRODUCT_REORDER_EDIT_PERMISSIONS,
    }
    http_method_names = ['get', 'head', 'options', 'put']

    def get(self, request, pk, warehouse_id):
        level = product_reorder_level(pk, warehouse_id, request.warehouse_scope)
        return Response(ReorderLevelSerializer({'reorder_level': level}).data)

    def put(self, request, pk, warehouse_id):
        level = update_product_reorder_level(request.user, pk, warehouse_id, request.data)
        return Response(ReorderLevelSerializer({'reorder_level': level}).data)


class ReorderAlertSerializer(serializers.Serializer):
    item_type = serializers.CharField()
    product_id = serializers.IntegerField()
    warehouse_id = serializers.IntegerField()
    name = serializers.CharField()
    sku = serializers.CharField()
    warehouse_name = serializers.CharField()
    unit_code = serializers.CharField()
    quantity = serializers.DecimalField(source='on_hand', max_digits=18, decimal_places=6)
    reorder_level = serializers.DecimalField(max_digits=18, decimal_places=6)
    detail_url = serializers.SerializerMethodField()

    def get_detail_url(self, row):
        route = ('raw_material_pages:material-detail' if row['item_type'] == 'raw_material'
                 else 'inventory_pages:product-detail')
        return reverse(route, args=[row['product_id']])


@method_decorator(never_cache, name='dispatch')
class ReorderAlertListAPIView(WarehouseScopeAPIMixin, BaseAPIMixin, ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ReorderAlertSerializer
    pagination_class = BasePagination
    http_method_names = ['get', 'head', 'options']

    def get_queryset(self):
        return reorder_alert_queryset(self.request.user, self.request.warehouse_scope)
