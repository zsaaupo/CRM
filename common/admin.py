from django.contrib import admin
from django.core.exceptions import PermissionDenied

from .models import (
    ERPBranding, GatewayPayout, GatewayRefund, MailSetting, SmsDeliveryLog, SmsGatewaySetting,
    PaymentAttempt, PaymentGateway, PaymentScope,
    ProductReorderLevel, ProductStatus, TradeStatus,
)


class AuditedAdmin(admin.ModelAdmin):
    audit_fields = ('create_by', 'modified_by')

    def get_readonly_fields(self, request, obj=None):
        excluded = self.get_exclude(request, obj) or ()
        return [
            field.name for field in self.opts.concrete_fields
            if field.name not in excluded and (not field.editable or field.name in self.audit_fields)
        ]

    def save_model(self, request, obj, form, change):
        if not change:
            obj.create_by = request.user.get_username()
        obj.modified_by = request.user.get_username()
        super().save_model(request, obj, form, change)


@admin.register(SmsGatewaySetting)
class SmsGatewaySettingAdmin(admin.ModelAdmin):
    list_display = ('provider', 'is_default', 'updated_at', 'modified_by')
    readonly_fields = ('provider', 'is_default', 'updated_at', 'modified_by')
    fields = readonly_fields
    search_fields = ('provider',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm('common.view_smsgatewaysetting')

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SmsDeliveryLog)
class SmsDeliveryLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'provider', 'purpose', 'recipient_masked', 'status', 'provider_message_id')
    list_filter = ('provider', 'purpose', 'status')
    search_fields = ('recipient_masked', 'provider_message_id')
    readonly_fields = ('gateway', 'provider', 'purpose', 'recipient_masked', 'status',
                       'provider_message_id', 'provider_code', 'detail', 'created_at')
    fields = readonly_fields
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm('common.view_smsdeliverylog')

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ProductStatus, TradeStatus)
class ProductStatusAdmin(admin.ModelAdmin):
    list_display = ['name', 'code', 'is_active']
    search_fields = ['name', 'code']
    list_filter = ['is_active']
    readonly_fields = ['created_at', 'updated_at', 'create_by', 'modified_by']

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        return fields + ['code'] if obj else fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.create_by = request.user.get_username()
        obj.modified_by = request.user.get_username()
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and not (obj and obj.code == 'draft')

    def delete_queryset(self, request, queryset):
        if queryset.filter(code='draft').exists():
            raise PermissionDenied('The default draft status cannot be deleted.')
        super().delete_queryset(request, queryset)


@admin.register(ERPBranding)
class ERPBrandingAdmin(admin.ModelAdmin):
    fields = ('has_custom_logo', 'updated_at', 'modified_by')
    list_display = fields
    readonly_fields = fields

    @admin.display(boolean=True, description='Custom logo')
    def has_custom_logo(self, obj):
        return obj.logo_revision is not None

    def get_queryset(self, request):
        return super().get_queryset(request).defer('logo')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MailSetting)
class MailSettingAdmin(admin.ModelAdmin):
    fields = ('mail_driver', 'mail_host', 'mail_port', 'mail_address', 'mail_from_name', 'username',
              'encryption', 'has_password', 'updated_at', 'modified_by')
    list_display = ('mail_driver', 'mail_host', 'mail_port', 'mail_address', 'encryption', 'updated_at', 'modified_by')
    readonly_fields = fields

    @admin.display(boolean=True, description='Password configured')
    def has_password(self, obj):
        return bool(obj.password)

    def get_queryset(self, request):
        return super().get_queryset(request).defer('password')

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ProductReorderLevel)
class ProductReorderLevelAdmin(admin.ModelAdmin):
    list_display = ('product', 'warehouse', 'reorder_level')
    list_select_related = ('product', 'warehouse')
    search_fields = ('product__name', 'product__sku', 'warehouse__name')
    raw_id_fields = ('product', 'warehouse')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'product':
            kwargs['queryset'] = db_field.remote_field.model.objects.regular_products()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ReadOnlyPaymentAdmin(admin.ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PaymentScope)
class PaymentScopeAdmin(ReadOnlyPaymentAdmin):
    fields = list_display = ('code', 'name', 'is_active')


@admin.register(PaymentGateway)
class PaymentGatewayAdmin(ReadOnlyPaymentAdmin):
    fields = ('provider', 'mode', 'clearing_account', 'scopes')
    list_display = ('provider', 'mode', 'clearing_account')

    def get_queryset(self, request):
        return super().get_queryset(request).defer('credentials')


@admin.register(PaymentAttempt)
class PaymentAttemptAdmin(ReadOnlyPaymentAdmin):
    list_display = ('merchant_reference', 'gateway', 'mode', 'status', 'currency', 'amount', 'created_at')
    fields = (*list_display, 'provider_reference', 'provider_method', 'provider_gross_amount', 'provider_net_amount',
              'ticket', 'scope', 'clearing_account', 'payout', 'review_reason')
    search_fields = ('merchant_reference', 'provider_reference')

    def get_queryset(self, request):
        return super().get_queryset(request).defer('credential_snapshot', 'checkout_url', 'checkout_methods')


@admin.register(GatewayRefund)
class GatewayRefundAdmin(ReadOnlyPaymentAdmin):
    fields = list_display = ('reference', 'attempt', 'sales_return', 'amount', 'confirmed_by', 'recorded_at')


@admin.register(GatewayPayout)
class GatewayPayoutAdmin(ReadOnlyPaymentAdmin):
    fields = list_display = ('reference', 'transfer', 'fee_transaction', 'recorded_by', 'recorded_at')
