from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect

from account.page_views import ProtectedAccountPageView
from people.models import Party

from .models import SmsDispatch, SmsTemplate
from .services.sms_dispatch import SEARCH_SMS_CUSTOMERS, SEND_SMS, VIEW_SMS_TEMPLATES, queue_sms
from .services.sms_gateways import normalize_phone_number
from .sms_forms import CreateSmsForm, SmsTemplateForm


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
