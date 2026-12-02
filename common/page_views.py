from django.urls import reverse

from account.page_views import ProtectedAccountPageView
from .models import MailSetting
from .services.branding import CHANGE_LOGO, VIEW_LOGO
from .services.mail_settings import CHANGE_MAIL_SETTINGS, VIEW_MAIL_SETTINGS
from .services.sms_gateways import CHANGE_SMS_GATEWAYS, VIEW_SMS_GATEWAYS
from .services.payment_checkout import POS_PAYMENT_CHANGE, POS_PAYMENT_VIEW
from .services.payment_gateways import ADD_SCOPE, CHANGE_GATEWAYS, CHANGE_SCOPE, VIEW_GATEWAYS, VIEW_SCOPES


class LogoSettingsPageView(ProtectedAccountPageView):
    template_name = 'common/logo_settings.html'
    permission_required = (VIEW_LOGO,)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='settings', settings_key='logo', page_label='Logo',
            logo_api_url=reverse('common:logo-settings'), can_change_logo=self.request.user.has_perms(CHANGE_LOGO),
            **kwargs,
        )


class MailSettingsPageView(ProtectedAccountPageView):
    template_name = 'common/mail_settings.html'
    permission_required = VIEW_MAIL_SETTINGS

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='settings',
            settings_key='mail-settings',
            page_label='Email settings',
            mail_api_url=reverse('common:mail-settings'),
            can_change_mail=self.request.user.has_perms(CHANGE_MAIL_SETTINGS),
            mail_transport=MailSetting.Driver.SMTP.label,
            mail_encryptions=MailSetting.Encryption.choices,
            **kwargs,
        )


class SmsGatewaySettingsPageView(ProtectedAccountPageView):
    template_name = 'common/sms_settings.html'
    permission_required = VIEW_SMS_GATEWAYS

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            page_section='settings', settings_key='sms-gateways', page_label='SMS gateways',
            sms_api_url=reverse('common:sms-gateways'),
            can_change_sms=self.request.user.has_perms(CHANGE_SMS_GATEWAYS),
            **kwargs,
        )


class PaymentSettingsPageView(ProtectedAccountPageView):
    template_name = 'common/payment_settings.html'
    settings_key = ''
    heading = ''
    api_name = ''
    change_permissions = ()

    def get_context_data(self, **kwargs):
        user = self.request.user
        return super().get_context_data(
            page_section='settings', settings_key=self.settings_key, page_label=self.heading,
            payment_api_url=reverse(self.api_name), can_change=user.has_perms(self.change_permissions),
            can_add_scope=user.has_perms(ADD_SCOPE), **kwargs,
        )


class PaymentGatewaysPageView(PaymentSettingsPageView):
    settings_key = 'payment-gateways'
    heading = 'Payment gateways'
    api_name = 'common:payment-gateways'
    permission_required = VIEW_GATEWAYS
    change_permissions = CHANGE_GATEWAYS


class PaymentScopesPageView(PaymentSettingsPageView):
    settings_key = 'payment-scopes'
    heading = 'Payment scopes'
    api_name = 'common:payment-scopes'
    permission_required = VIEW_SCOPES
    change_permissions = CHANGE_SCOPE


class PaymentReviewPageView(PaymentSettingsPageView):
    settings_key = 'payment-review'
    heading = 'Payment review'
    api_name = 'common:payment-review'
    permission_required = (POS_PAYMENT_VIEW,)
    change_permissions = (POS_PAYMENT_VIEW, POS_PAYMENT_CHANGE)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            can_match_payout=self.request.user.has_perms(
                (*self.change_permissions, 'accounting.view_accounttransfer', 'accounting.view_accounttransaction')),
            **kwargs,
        )


class TradeStatusPageView(ProtectedAccountPageView):
    mode = 'list'

    def get_permission_required(self):
        permissions = ['common.view_tradestatus']
        if self.mode == 'add':
            permissions.append('common.add_tradestatus')
        elif self.mode == 'edit':
            permissions.append('common.change_tradestatus')
        return permissions

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        heading = 'Trade status list' if self.mode == 'list' else f'{self.mode.capitalize()} trade status'
        context.update({
            'page_section': 'settings', 'settings_key': 'trade-status', 'section_label': 'Settings',
            'page_mode': self.mode, 'page_label': heading, 'form_heading': heading,
            'resource': {'singular': 'trade status', 'plural': 'trade statuses'},
            'list_url': reverse('common_pages:trade-status-list'),
            'add_url': reverse('common_pages:add-trade-status'),
            'list_api_url': reverse('common:trade-status-list-view'),
            'create_api_url': reverse('common:trade-status-list'),
            'fields_template': 'inventory/fields/status.html',
            'save_label': 'Save changes' if self.mode == 'edit' else 'Add trade status',
            'can_add': user.has_perm('common.add_tradestatus'),
            'can_delete': user.has_perm('common.delete_tradestatus'),
            'columns': [
                {'key': key, 'label': label, 'type': kind}
                for key, label, kind in [
                    ('name', 'Name', 'text'), ('code', 'Code', 'text'),
                    ('description', 'Description', 'text'), ('is_active', 'Status', 'status'),
                ]
            ],
        })
        can_change = user.has_perm('common.change_tradestatus')
        if can_change or context['can_delete']:
            context['columns'].append({'key': 'actions', 'label': 'Actions', 'type': 'edit'})
        if can_change:
            context['edit_url_template'] = reverse('common_pages:edit-trade-status', args=[0])
        if context['can_delete']:
            context['delete_url_template'] = reverse('common:trade-status-detail', args=[0])
        if self.mode == 'edit':
            context.update({
                'lock_code': True, 'form_method': 'PATCH',
                'detail_api_url': reverse('common:trade-status-detail', args=[self.kwargs['pk']]),
                'create_api_url': reverse('common:trade-status-update', args=[self.kwargs['pk']]),
            })
        return context


class TradeStatusListPageView(TradeStatusPageView):
    template_name = 'inventory/list.html'


class TradeStatusAddPageView(TradeStatusPageView):
    template_name = 'inventory/add.html'
    mode = 'add'


class TradeStatusEditPageView(TradeStatusAddPageView):
    mode = 'edit'
