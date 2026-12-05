from decimal import Decimal
from uuid import uuid4

from django.core.validators import MinValueValidator
from django.conf import settings
from django.db import models
from django.utils import timezone

class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    create_by = models.CharField(max_length=255, null=True)
    modified_by = models.CharField(max_length=255, null=True)

    class Meta:
        abstract = True


class VATPricedOrder(models.Model):
    shipping_vat = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'), editable=False)
    shipping_vat_included = models.BooleanField(default=False, editable=False)

    class Meta:
        abstract = True

    @property
    def shipping_net(self):
        amount = Decimal(self.shipping_cost)
        return amount - Decimal(self.shipping_vat) if self.shipping_vat_included else amount


class VATPricedLine(models.Model):
    tax_inclusive = models.BooleanField(default=False, editable=False)

    class Meta:
        abstract = True


class Status(TimeStampedModel):
    code = models.SlugField(max_length=32, unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        abstract = True
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name


class ProductStatus(Status):
    class Meta(Status.Meta):
        verbose_name = 'product status'
        verbose_name_plural = 'product statuses'


class TradeStatus(Status):
    class Meta(Status.Meta):
        verbose_name = 'trade status'
        verbose_name_plural = 'trade statuses'


class ERPBranding(TimeStampedModel):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    logo = models.BinaryField(default=bytes, blank=True)
    logo_revision = models.UUIDField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = 'ERP branding'
        verbose_name_plural = 'ERP branding'
        default_permissions = ('view', 'change')
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='common_erpbranding_singleton')]

    def __str__(self):
        return 'ERP logo'


class MailSetting(TimeStampedModel):
    class Driver(models.TextChoices):
        SMTP = 'smtp', 'SMTP'

    class Encryption(models.TextChoices):
        TLS = 'tls', 'TLS'
        SSL = 'ssl', 'SSL'
        NONE = 'null', 'None'

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    mail_driver = models.CharField(max_length=16, choices=Driver.choices, default=Driver.SMTP)
    mail_host = models.CharField(max_length=255)
    mail_port = models.PositiveIntegerField()
    mail_address = models.EmailField(max_length=254)
    mail_from_name = models.CharField(max_length=150)
    username = models.CharField(max_length=255)
    password = models.TextField(editable=False)
    encryption = models.CharField(max_length=10, choices=Encryption.choices, default=Encryption.TLS)

    class Meta:
        verbose_name = 'mail setting'
        verbose_name_plural = 'mail settings'
        default_permissions = ('view', 'change')
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='common_mailsetting_singleton')]

    def __str__(self):
        return f'{self.mail_driver}: {self.mail_address}' if self.mail_address else 'Mail settings'


class SmsGatewaySetting(TimeStampedModel):
    class Provider(models.TextChoices):
        REVE_SMS = 'revesms', 'ReveSMS'
        BD_BULK_SMS = 'bdbulksms', 'BD Bulk SMS'
        TONKRA = 'tonkra', 'Tonkra'
        TWILIO = 'twilio', 'Twilio'
        CLICKATELL = 'clickatell', 'Clickatell'

    provider = models.CharField(max_length=20, choices=Provider.choices, unique=True)
    credentials = models.TextField(editable=False)
    is_default = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'SMS gateway setting'
        verbose_name_plural = 'SMS gateway settings'
        default_permissions = ('view', 'change')
        constraints = [
            models.UniqueConstraint(
                fields=['is_default'], condition=models.Q(is_default=True),
                name='common_sms_single_default_gateway',
            ),
        ]

    def __str__(self):
        return self.get_provider_display()


class SmsDeliveryLog(models.Model):
    class Status(models.TextChoices):
        ACCEPTED = 'accepted', 'Accepted by provider'
        FAILED = 'failed', 'Failed'

    gateway = models.ForeignKey(
        SmsGatewaySetting, null=True, blank=True, on_delete=models.SET_NULL, related_name='delivery_logs',
    )
    provider = models.CharField(max_length=20, blank=True)
    purpose = models.CharField(max_length=40, default='system')
    recipient_masked = models.CharField(max_length=32)
    status = models.CharField(max_length=12, choices=Status.choices)
    provider_message_id = models.CharField(max_length=150, blank=True)
    provider_code = models.CharField(max_length=80, blank=True)
    detail = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'SMS delivery log'
        verbose_name_plural = 'SMS delivery logs'
        default_permissions = ('view',)
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.provider or "SMS"} {self.status} to {self.recipient_masked}'


class SmsTemplate(TimeStampedModel):
    name = models.CharField(max_length=150)
    content = models.TextField(max_length=1000)
    default_sales = models.BooleanField(default=False)
    default_ecommerce = models.BooleanField(default=False)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['default_sales'], condition=models.Q(default_sales=True),
                                    name='common_sms_template_one_sales_default'),
            models.UniqueConstraint(fields=['default_ecommerce'], condition=models.Q(default_ecommerce=True),
                                    name='common_sms_template_one_ecommerce_default'),
        ]

    def __str__(self):
        return self.name


class SmsDispatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    gateway = models.ForeignKey(SmsGatewaySetting, on_delete=models.PROTECT)
    message = models.TextField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ('add',)


class SmsDispatchRecipient(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        SENDING = 'sending', 'Sending'
        ACCEPTED = 'accepted', 'Accepted by gateway'
        FAILED = 'failed', 'Failed'
        UNKNOWN = 'unknown', 'Outcome unknown'

    dispatch = models.ForeignKey(SmsDispatch, on_delete=models.CASCADE, related_name='recipients')
    phone = models.CharField(max_length=16)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    claimed_at = models.DateTimeField(null=True, blank=True)
    delivery_log = models.ForeignKey(SmsDeliveryLog, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ['pk']
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=['dispatch', 'phone'], name='common_sms_dispatch_unique_phone')]
        indexes = [models.Index(fields=['status', 'available_at'], name='common_sms_queue_ready_idx')]

    @property
    def masked_phone(self):
        return f'{self.phone[:3]}…{self.phone[-4:]}'


class LanguageSettings(TimeStampedModel):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled_languages = models.JSONField(default=list)
    default_language = models.CharField(max_length=12, default='en-us')

    class Meta:
        default_permissions = ('view', 'change')
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='common_language_settings_singleton')]

    def __str__(self):
        return 'Language settings'


class DatabaseBackup(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        RUNNING = 'running', 'Running'
        READY = 'ready', 'Ready'
        FAILED = 'failed', 'Failed'
        EXPIRED = 'expired', 'Expired'

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    size = models.PositiveBigIntegerField(null=True, blank=True)
    detail = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['-created_at']
        default_permissions = ('view', 'add')
        permissions = [('download_databasebackup', 'Can download database backups')]

    def __str__(self):
        return str(self.pk)


class ProductReorderLevel(models.Model):
    product = models.ForeignKey('inventory.Product', on_delete=models.CASCADE, related_name='reorder_levels')
    warehouse = models.ForeignKey('warehouse.WareHouse', on_delete=models.CASCADE,
                                  related_name='product_reorder_levels')
    reorder_level = models.DecimalField(max_digits=18, decimal_places=6,
                                        validators=[MinValueValidator(Decimal('0'))])

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=['product', 'warehouse'], name='common_reorder_product_warehouse_unique'),
            models.CheckConstraint(condition=models.Q(reorder_level__gte=0), name='common_reorder_level_nonnegative'),
        ]


class PaymentScope(models.Model):
    code = models.SlugField(max_length=32, primary_key=True)
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'code']
        default_permissions = ('view', 'add', 'change')

    def __str__(self):
        return self.name


class PaymentGateway(models.Model):
    class Mode(models.TextChoices):
        SANDBOX = 'sandbox', 'Sandbox'
        LIVE = 'live', 'Live'

    provider = models.SlugField(max_length=32, primary_key=True)
    mode = models.CharField(max_length=7, choices=Mode.choices, default=Mode.SANDBOX)
    scopes = models.ManyToManyField(PaymentScope, blank=True, related_name='gateways')
    credentials = models.JSONField(default=dict, editable=False)
    clearing_account = models.ForeignKey('accounting.FinancialAccount', null=True, blank=True,
                                         on_delete=models.PROTECT)

    class Meta:
        default_permissions = ('view', 'change')

    def __str__(self):
        return self.provider


class GatewayPayout(models.Model):
    reference = models.CharField(max_length=150)
    transfer = models.OneToOneField('accounting.AccountTransfer', on_delete=models.PROTECT)
    fee_transaction = models.OneToOneField('accounting.AccountTransaction', null=True, blank=True,
                                           on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    recorded_by = models.CharField(max_length=255)

    class Meta:
        default_permissions = ()


class PaymentAttempt(models.Model):
    class Status(models.TextChoices):
        STARTING = 'starting', 'Starting'
        PENDING = 'pending', 'Pending'
        FAILED = 'failed', 'Failed'
        CANCELLED = 'cancelled', 'Cancelled'
        REVIEW = 'review', 'Needs review'
        COMPLETED = 'completed', 'Completed'
        REFUNDED = 'refunded', 'Refunded'

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    gateway = models.ForeignKey(PaymentGateway, on_delete=models.PROTECT)
    scope = models.ForeignKey(PaymentScope, on_delete=models.PROTECT)
    ticket = models.ForeignKey('sale.POSTicket', on_delete=models.PROTECT, related_name='gateway_attempts')
    ticket_revision = models.PositiveIntegerField()
    clearing_account = models.ForeignKey('accounting.FinancialAccount', on_delete=models.PROTECT)
    payout = models.ForeignKey(GatewayPayout, null=True, blank=True, on_delete=models.PROTECT, related_name='attempts')
    mode = models.CharField(max_length=7, choices=PaymentGateway.Mode.choices)
    credential_snapshot = models.TextField(editable=False)
    quote = models.CharField(max_length=64)
    merchant_reference = models.CharField(max_length=30, unique=True)
    provider_reference = models.CharField(max_length=100, blank=True)
    provider_method = models.CharField(max_length=100, blank=True)
    provider_gross_amount = models.DecimalField(max_digits=13, decimal_places=2, null=True)
    provider_net_amount = models.DecimalField(max_digits=13, decimal_places=2, null=True)
    amount = models.DecimalField(max_digits=13, decimal_places=2)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.STARTING)
    checkout_url = models.URLField(max_length=1000, blank=True)
    checkout_methods = models.JSONField(default=list, blank=True)
    review_reason = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ('view', 'change')
        constraints = [
            models.UniqueConstraint(fields=['ticket', 'ticket_revision'], name='common_payment_ticket_revision'),
            models.UniqueConstraint(fields=['gateway', 'mode', 'provider_reference'],
                                    condition=~models.Q(provider_reference=''), name='common_payment_provider_reference'),
        ]


class GatewayRefund(models.Model):
    attempt = models.ForeignKey(PaymentAttempt, on_delete=models.PROTECT, related_name='refunds')
    reference = models.CharField(max_length=100, unique=True)
    sales_return = models.OneToOneField('sale.SalesReturn', null=True, blank=True, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=13, decimal_places=2)
    confirmed_by = models.CharField(max_length=255)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
