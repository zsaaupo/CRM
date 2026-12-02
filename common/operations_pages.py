from functools import partial
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy

from account.page_views import ProtectedAccountPageView
from account.permissions import lock_user_access

from .localization import LANGUAGE_CHANGE, LANGUAGE_SESSION_KEY, LANGUAGE_VIEW, language_options
from .models import DatabaseBackup, LanguageSettings
from .services.database_backups import (
    BACKUP_CREATE, BACKUP_DOWNLOAD, BACKUP_VIEW, backup_file, database_path, start_backup,
)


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
