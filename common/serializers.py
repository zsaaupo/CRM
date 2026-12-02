from copy import copy
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .models import MailSetting, TradeStatus
from .services.mail_settings import is_valid_mail_host
from .services.payment_gateways import MODE_PROVIDERS, PROVIDERS
from .services.sms_gateways import SMS_GATEWAYS


AUDIT_FIELDS = ['id', 'created_at', 'updated_at', 'create_by', 'modified_by']


def model_validation_errors(exc):
    errors = exc.message_dict if hasattr(exc, 'message_dict') else {'__all__': exc.messages}
    return {
        'non_field_errors' if name == '__all__' else name: messages
        for name, messages in errors.items()
    }


class CatalogSerializer(serializers.ModelSerializer):
    """Run model business rules for both new records and merged partial updates."""

    def validate(self, attrs):
        attrs = super().validate(attrs)
        candidate = copy(self.instance) if self.instance else self.Meta.model()
        for name, value in attrs.items():
            setattr(candidate, name, value)
        try:
            candidate.full_clean(exclude=['created_at', 'updated_at', 'create_by', 'modified_by'])
        except DjangoValidationError as exc:
            raise serializers.ValidationError(model_validation_errors(exc)) from exc
        for name in ('sku', 'name'):
            if name in attrs:
                attrs[name] = getattr(candidate, name)
        return attrs


class NestedItemsValidationMixin:
    def validate(self, attrs):
        # Validate the header separately from its nested lines.
        items = attrs.pop('items', None)
        attrs = super().validate(attrs)
        if items is not None:
            attrs['items'] = items
        return attrs


class ImmutableCodeMixin:
    def validate_code(self, value):
        if self.instance and value != self.instance.code:
            raise serializers.ValidationError('The code cannot be changed after creation.')
        return value


class TradeStatusSerializer(ImmutableCodeMixin, CatalogSerializer):
    class Meta:
        model = TradeStatus
        fields = ['id', 'name', 'code', 'description', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class ReturnCompleteSerializer(serializers.Serializer):
    return_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    is_completed = serializers.BooleanField()

    def validate_is_completed(self, value):
        if not value:
            raise serializers.ValidationError('This field must be true to complete the return.')
        return value


class ReorderLevelSerializer(serializers.Serializer):
    reorder_level = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal('0'), allow_null=True,
    )


class PaymentScopeInput(serializers.Serializer):
    code = serializers.RegexField(
        r'^[a-z0-9]+(?:-[a-z0-9]+)*$', max_length=32,
        error_messages={'invalid': 'Use lowercase letters, digits, and single hyphens between words.'},
    )
    name = serializers.CharField(max_length=100)
    is_active = serializers.BooleanField(default=True)


class GatewaySettingsInput(serializers.Serializer):
    provider = serializers.ChoiceField(choices=PROVIDERS)
    mode = serializers.ChoiceField(choices=('sandbox', 'live'), default='sandbox')
    scopes = serializers.ListField(child=serializers.SlugField(max_length=32), max_length=32)
    credentials = serializers.DictField(
        child=serializers.CharField(max_length=4096, allow_blank=True, trim_whitespace=False), default=dict)
    clearing_account = serializers.IntegerField(min_value=1, allow_null=True, default=None)

    def validate(self, attrs):
        if attrs['mode'] == 'live' and attrs['provider'] not in MODE_PROVIDERS:
            raise serializers.ValidationError({'mode': 'This provider has no environment selector.'})
        return attrs


class GatewayBatchInput(serializers.Serializer):
    gateways = GatewaySettingsInput(many=True, allow_empty=False, max_length=len(PROVIDERS))

    def validate_gateways(self, entries):
        if len({entry['provider'] for entry in entries}) != len(entries):
            raise serializers.ValidationError('Enter each provider once.')
        return entries


class SmsGatewaySettingsInput(serializers.Serializer):
    provider = serializers.ChoiceField(choices=[(key, value['label']) for key, value in SMS_GATEWAYS.items()])
    is_default = serializers.BooleanField(default=False)
    credentials = serializers.DictField(
        child=serializers.CharField(max_length=4096, allow_blank=True, trim_whitespace=False), default=dict,
    )


class GatewayCustomerInput(serializers.Serializer):
    name = serializers.CharField(max_length=50, required=False)
    email = serializers.EmailField(max_length=50, required=False)
    phone = serializers.CharField(max_length=20, required=False)
    address = serializers.CharField(max_length=50, required=False)
    city = serializers.CharField(max_length=50, required=False)
    postcode = serializers.CharField(max_length=30, required=False)
    country = serializers.CharField(max_length=50, required=False)


class GatewayStartInput(serializers.Serializer):
    key = serializers.UUIDField()
    revision = serializers.IntegerField(min_value=0)
    quote = serializers.RegexField(r'^[a-f0-9]{64}$')
    provider = serializers.ChoiceField(choices=PROVIDERS)
    cart = serializers.DictField()
    customer_details = GatewayCustomerInput(default=dict)

    def validate_cart(self, value):
        from sale.serializers import CartInput

        cart = CartInput(data=value)
        cart.is_valid(raise_exception=True)
        return cart.validated_data


class GatewayRefundInput(serializers.Serializer):
    reference = serializers.RegexField(r'^[a-zA-Z0-9_-]{1,100}$')
    sales_return = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    statement_amount = serializers.DecimalField(13, 2, min_value=Decimal('0.01'), required=False)


class GatewayPayoutInput(serializers.Serializer):
    attempts = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=200)
    reference = serializers.CharField(max_length=150)
    transfer = serializers.IntegerField(min_value=1)
    fee_transaction = serializers.IntegerField(min_value=1, allow_null=True, default=None)

    def validate_attempts(self, values):
        if len(values) != len(set(values)):
            raise serializers.ValidationError('Select each payment once.')
        return values


class MailSettingInput(serializers.Serializer):
    mail_driver = serializers.ChoiceField(choices=MailSetting.Driver.choices, required=False)
    mail_host = serializers.CharField(max_length=255)
    mail_port = serializers.IntegerField(min_value=1, max_value=65535)
    mail_address = serializers.EmailField(max_length=254)
    mail_from_name = serializers.CharField(max_length=150)
    username = serializers.CharField(max_length=255)
    password = serializers.CharField(
        max_length=512, required=False, allow_blank=True, trim_whitespace=False, write_only=True,
    )
    encryption = serializers.ChoiceField(choices=MailSetting.Encryption.choices)

    def validate_mail_host(self, value):
        host = value.strip()
        if not is_valid_mail_host(host):
            raise serializers.ValidationError('Enter a valid hostname or IP address.')
        return host

    def validate_mail_from_name(self, value):
        name = value.strip()
        if not name or any(char in name for char in ('\r', '\n')):
            raise serializers.ValidationError('Enter a valid sender display name.')
        return name

    def validate_username(self, value):
        username = value.strip()
        if not username or any(char in username for char in ('\r', '\n')):
            raise serializers.ValidationError('Enter a valid username.')
        return username

    def validate_password(self, value):
        if value and not value.strip():
            raise serializers.ValidationError('Enter a valid password.')
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        existing = self.context.get('existing')
        has_saved_password = bool(existing and existing.password)
        if not attrs.get('password') and not has_saved_password:
            raise serializers.ValidationError({'password': ['This field is required.']})
        return attrs
