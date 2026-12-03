from functools import partial
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy

from account.page_views import ProtectedAccountPageView
from account.permissions import lock_user_access
from people.models import Party

from .localization import LANGUAGE_CHANGE, LANGUAGE_SESSION_KEY, LANGUAGE_VIEW, language_options
from .models import DatabaseBackup, LanguageSettings, MailSetting, SmsDispatch, SmsTemplate
from .services.branding import CHANGE_LOGO, VIEW_LOGO
from .services.database_backups import (
    BACKUP_CREATE, BACKUP_DOWNLOAD, BACKUP_VIEW, backup_file, database_path, start_backup,
)
from .services.mail_settings import CHANGE_MAIL_SETTINGS, VIEW_MAIL_SETTINGS
from .services.payment_checkout import POS_PAYMENT_CHANGE, POS_PAYMENT_VIEW
from .services.payment_gateways import ADD_SCOPE, CHANGE_GATEWAYS, CHANGE_SCOPE, VIEW_GATEWAYS, VIEW_SCOPES
from .services.sms_dispatch import SEARCH_SMS_CUSTOMERS, SEND_SMS, VIEW_SMS_TEMPLATES, queue_sms
from .services.sms_gateways import CHANGE_SMS_GATEWAYS, VIEW_SMS_GATEWAYS, normalize_phone_number
from .sms_forms import CreateSmsForm, SmsTemplateForm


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


# Language settings

class LanguageSettingsForm(forms.Form):
    enabled_languages = forms.MultipleChoiceField(widget=forms.CheckboxSelectMultiple, label=gettext_lazy('Enabled languages'))
    default_language = forms.ChoiceField(widget=forms.Select(attrs={'class': 'form-input'}), label=gettext_lazy('Default language'))

    def __init__(self, *args, can_change=True, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.choices = settings.LANGUAGES
            field.disabled = not can_change

    def clean(self):
        values = super().clean()
        if values.get('enabled_languages') and values.get('default_language') not in values['enabled_languages']:
            self.add_error('default_language', _('Choose a default from the enabled languages.'))
        return values


class LanguageSettingsPage(ProtectedAccountPageView):
    template_name = 'common/languages.html'
    extra_context = {'page_section': 'settings'}

    def get_permission_required(self):
        return LANGUAGE_CHANGE if self.request.method == 'POST' else LANGUAGE_VIEW

    def show(self, form):
        return self.render_to_response(self.get_context_data(
            form=form, page_label=_('Languages'), can_change=self.request.user.has_perms(LANGUAGE_CHANGE),
        ))

    def get(self, request, **kwargs):
        enabled, default = language_options()
        return self.show(LanguageSettingsForm(
            initial={'enabled_languages': list(enabled), 'default_language': default},
            can_change=request.user.has_perms(LANGUAGE_CHANGE),
        ))

    @transaction.atomic
    def post(self, request, **kwargs):
        form = LanguageSettingsForm(request.POST)
        if not form.is_valid():
            return self.show(form)
        LanguageSettings.objects.filter(pk=1).update(updated_at=F('updated_at'))
        actor = request.user.get_username()
        values = {**form.cleaned_data, 'modified_by': actor}
        LanguageSettings.objects.update_or_create(pk=1, defaults=values, create_defaults={**values, 'create_by': actor})
        messages.success(request, _('Language settings saved.'))
        return redirect('common_pages:languages')


class LanguagePreferencePage(ProtectedAccountPageView):
    template_name = 'common/languages.html'

    def preference_form(self, data=None):
        enabled = self.request.workspace_languages
        form = forms.Form(data)
        form.fields['language'] = forms.ChoiceField(
            choices=[('', _('Use workspace default')), *enabled.items()], required=False,
            initial=self.request.session.get(LANGUAGE_SESSION_KEY, ''), label=_('My language'),
            widget=forms.Select(attrs={'class': 'form-input'}),
        )
        return form

    def show(self, form):
        return self.render_to_response(self.get_context_data(
            form=form, page_label=_('My language'), can_change=True, personal=True,
        ))

    def get(self, request, **kwargs):
        return self.show(self.preference_form())

    def post(self, request, **kwargs):
        form = self.preference_form(request.POST)
        if not form.is_valid():
            return self.show(form)
        code = form.cleaned_data['language']
        if code:
            request.session[LANGUAGE_SESSION_KEY] = code
        else:
            request.session.pop(LANGUAGE_SESSION_KEY, None)
        return redirect('common_pages:language-preference')


# Database backups

class QueueBackupForm(forms.Form):
    request_id = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)


class DatabaseBackupPage(ProtectedAccountPageView):
    template_name = 'common/database_backup.html'
    extra_context = {'page_section': 'settings', 'page_label': 'Backup database'}

    def get_permission_required(self):
        return BACKUP_CREATE if self.request.method == 'POST' else BACKUP_VIEW

    def show(self, form):
        user = self.request.user
        jobs = DatabaseBackup.objects.select_related('requested_by')
        return self.render_to_response(self.get_context_data(
            form=form, page=Paginator(jobs, 20).get_page(self.request.GET.get('page')), now=timezone.now(),
            can_create=user.has_perms(BACKUP_CREATE), can_download=user.has_perms(BACKUP_DOWNLOAD),
            supported=database_path() is not None,
        ))

    def get(self, request, **kwargs):
        return self.show(QueueBackupForm())

    @transaction.atomic
    def post(self, request, **kwargs):
        form = QueueBackupForm(request.POST)
        if not form.is_valid():
            return self.show(form)
        if database_path() is None:
            form.add_error(None, 'Backups require a file-based SQLite database.')
            return self.show(form)
        lock_user_access([request.user.pk])
        job, created = DatabaseBackup.objects.get_or_create(
            pk=form.cleaned_data['request_id'], defaults={'requested_by': request.user},
        )
        if created:
            transaction.on_commit(partial(start_backup, job.pk))
        messages.success(request, 'Backup request recorded.')
        return redirect('common_pages:database-backups')


class DownloadBackupPage(ProtectedAccountPageView):
    permission_required = BACKUP_DOWNLOAD
    http_method_names = ['get']

    def get(self, request, **kwargs):
        from audit_log.services.services import record_activity

        job = get_object_or_404(DatabaseBackup, pk=kwargs['pk'], status=DatabaseBackup.Status.READY,
                               expires_at__gt=timezone.now())
        try:
            stream = backup_file(job.pk).open('rb')
        except FileNotFoundError as exc:
            raise Http404 from exc
        response = FileResponse(stream, as_attachment=True, filename=f'crm-{job.pk}.crmbackup',
                                content_type='application/octet-stream')
        try:
            record_activity(job, 'downloaded', actor=request.user)
        except Exception:
            response.close()
            raise
        return response


# SMS templates and dispatch

ADD_TEMPLATE = (*VIEW_SMS_TEMPLATES, 'common.add_smstemplate')
CHANGE_TEMPLATE = (*VIEW_SMS_TEMPLATES, 'common.change_smstemplate')
DELETE_TEMPLATE = (*VIEW_SMS_TEMPLATES, 'common.delete_smstemplate')
TEMPLATE_FIELDS = ('name', 'content', 'default_sales', 'default_ecommerce')
DEFAULT_FLAGS = ('default_sales', 'default_ecommerce')
TEMPLATE_SORTS = {'name': ('name', 'pk'), 'recent': ('-updated_at', '-pk')}


class SmsTemplateListPage(ProtectedAccountPageView):
    permission_required = VIEW_SMS_TEMPLATES
    template_name = 'common/sms_templates.html'
    extra_context = {'page_section': 'settings', 'page_label': 'SMS templates'}

    def get_context_data(self, **kwargs):
        user = self.request.user
        search = self.request.GET.get('q', '').strip()[:150]
        sort = self.request.GET.get('sort', 'name')
        templates = SmsTemplate.objects.filter(Q(name__icontains=search) | Q(content__icontains=search)).order_by(
            *TEMPLATE_SORTS.get(sort, TEMPLATE_SORTS['name']),
        )
        return super().get_context_data(
            **kwargs, search=search, sort=sort, page=Paginator(templates, 20).get_page(self.request.GET.get('page')),
            can_add=user.has_perms(ADD_TEMPLATE), can_change=user.has_perms(CHANGE_TEMPLATE),
            can_delete=user.has_perms(DELETE_TEMPLATE),
        )


class SmsTemplateFormPage(ProtectedAccountPageView):
    template_name = 'common/sms_template_form.html'
    editing = False

    def get_permission_required(self):
        return CHANGE_TEMPLATE if self.editing else ADD_TEMPLATE

    def show_form(self, form):
        return self.render_to_response(self.get_context_data(
            form=form, page_section='settings', page_label='Edit SMS template' if self.editing else 'Add SMS template',
        ))

    def get(self, request, **kwargs):
        initial = {}
        if self.editing:
            template = get_object_or_404(SmsTemplate, pk=kwargs['pk'])
            initial = {name: getattr(template, name) for name in TEMPLATE_FIELDS}
        return self.show_form(SmsTemplateForm(initial=initial))

    def post(self, request, **kwargs):
        form = SmsTemplateForm(request.POST)
        if form.is_valid():
            try:
                self.save_template(form.cleaned_data, request.user.get_username(), kwargs.get('pk'))
            except IntegrityError:
                form.add_error(None, 'The default template changed while saving. Review the defaults and try again.')
            else:
                messages.success(request, 'SMS template saved.')
                return redirect('common_pages:sms-templates')
        return self.show_form(form)

    @transaction.atomic
    def save_template(self, values, actor, pk):
        templates = SmsTemplate.objects.all()
        # Serialize template writes before changing either default, including on SQLite.
        templates.update(updated_at=F('updated_at'))
        template = get_object_or_404(templates, pk=pk) if self.editing else SmsTemplate(create_by=actor)
        for flag in DEFAULT_FLAGS:
            if values[flag]:
                for previous in templates.exclude(pk=pk).filter(**{flag: True}):
                    setattr(previous, flag, False)
                    previous.modified_by = actor
                    previous.save(update_fields=(flag, 'modified_by', 'updated_at'))
        for name, value in values.items():
            setattr(template, name, value)
        template.modified_by = actor
        template.save()


class SmsTemplateDeletePage(ProtectedAccountPageView):
    permission_required = DELETE_TEMPLATE
    http_method_names = ['post']

    def post(self, request, **kwargs):
        get_object_or_404(SmsTemplate, pk=kwargs['pk']).delete()
        messages.success(request, 'SMS template deleted.')
        return redirect('common_pages:sms-templates')


class CreateSmsPage(ProtectedAccountPageView):
    permission_required = SEND_SMS
    template_name = 'common/sms_compose.html'
    extra_context = {'page_section': 'settings', 'page_label': 'Create SMS'}

    def show_form(self, form):
        user = self.request.user
        templates = list(SmsTemplate.objects.values('id', 'name', 'content')) if user.has_perms(VIEW_SMS_TEMPLATES) else []
        return self.render_to_response(self.get_context_data(
            form=form, templates=templates, can_search_customers=user.has_perms(SEARCH_SMS_CUSTOMERS),
        ))

    def get(self, request, **kwargs):
        return self.show_form(CreateSmsForm())

    def post(self, request, **kwargs):
        form = CreateSmsForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                dispatch = queue_sms(request.user, data['request_id'], data['message'], data['recipients'])
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect('common_pages:sms-dispatch', pk=dispatch.pk)
        return self.show_form(form)


class SmsDispatchPage(ProtectedAccountPageView):
    permission_required = SEND_SMS
    template_name = 'common/sms_dispatch.html'
    extra_context = {'page_section': 'settings', 'page_label': 'SMS status'}

    def get_context_data(self, **kwargs):
        dispatch = get_object_or_404(
            SmsDispatch.objects.select_related('gateway').prefetch_related('recipients'),
            pk=self.kwargs['pk'], requested_by=self.request.user,
        )
        return super().get_context_data(**kwargs, dispatch=dispatch)


class SmsCustomerSearchPage(ProtectedAccountPageView):
    permission_required = SEARCH_SMS_CUSTOMERS

    def get(self, request, **kwargs):
        search = request.GET.get('q', '').strip()[:100]
        customers = []
        if len(search) >= 2:
            rows = Party.objects.filter(is_customer=True, is_active=True).exclude(phone='').filter(
                Q(name__icontains=search) | Q(code__icontains=search) | Q(phone__icontains=search),
            ).values('name', 'code', 'phone')[:20]
            for row in rows:
                try:
                    phone = normalize_phone_number(row['phone'])
                except ValueError:
                    continue
                customers.append({**row, 'phone': phone})
        return JsonResponse({'customers': customers})
