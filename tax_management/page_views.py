from io import BytesIO

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import OperationalError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect
from rest_framework.exceptions import APIException, PermissionDenied as APIPermissionDenied, ValidationError

from account.page_views import ProtectedAccountPageView
from account.permissions import has_role_permissions
from common.concurrency import is_operational_lock_error
from common.csv_files import csv_response
from report.rendering import render_pdf
from warehouse.scope import WarehouseScopePageMixin, all_warehouse_access, scoped_queryset, warehouse_scope
from warehouse.services import csv_text

from .forms import FilingForm, InputCreditForm, SupplierInvoiceForm, SupplierPurchaseForm, invoice_purchases
from .models import TaxDocument, TaxPeriod, TaxRegistration, TaxWarehouse
from .permissions import registration_scope
from .resources import RESOURCES, resource_for
from .services.operations import (
    activate_registration, close_period, create_record, document_within, file_period, period_totals,
    save_supplier_invoice, settlement_totals, verify_credit,
)


DOCUMENT_VIEW = ('tax_management.view_taxdocument',)
PURCHASE_VIEW = ('purchase.view_purchaseorder',)
INVOICE_ACCESS = ('tax_management.add_supplierinvoice', 'tax_management.change_supplierinvoice')


def may_edit_supplier_invoice(user):
    return has_role_permissions(user, PURCHASE_VIEW) and any(has_role_permissions(user, (p,)) for p in INVOICE_ACCESS)


def tax_links(user):
    if not user.is_authenticated or not user.is_active:
        return []
    grants = user.get_group_permissions() if not user.is_superuser else set()
    links = [(key, spec.label) for key, spec in RESOURCES.items() if user.is_superuser or spec.permission('view') in grants]
    if user.is_superuser or grants.issuperset(DOCUMENT_VIEW):
        links.insert(0, ('documents', 'VAT documents'))
    if user.is_superuser or (grants.issuperset(PURCHASE_VIEW) and grants.intersection(INVOICE_ACCESS)):
        links.append(('supplier-invoices', 'Supplier invoices'))
    return links


class TaxPage(WarehouseScopePageMixin, ProtectedAccountPageView):
    def get_context_data(self, **kwargs):
        return super().get_context_data(page_section='tax', tax_tabs=tax_links(self.request.user), **kwargs)

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except APIPermissionDenied as exc:
            raise PermissionDenied(str(exc.detail)) from exc

    def page(self, records):
        return Paginator(records, 20).get_page(self.request.GET.get('page'))

    @property
    def scope(self):
        return warehouse_scope(self.request.user)

    def save_form(self, form, operation, *args):
        try:
            return operation(*args)
        except ValidationError as exc:
            errors = exc.detail if isinstance(exc.detail, dict) else {None: exc.detail}
            for field, values in errors.items():
                form.add_error(field if field in form.fields else None, values)
        except OperationalError as exc:
            if not is_operational_lock_error(exc):
                raise
            form.add_error(None, 'VAT records are being updated. Please retry.')
        return None


class TaxHomePage(TaxPage):
    def has_permission(self):
        return super().has_permission() and bool(tax_links(self.request.user))

    def get(self, request):
        key = tax_links(request.user)[0][0]
        if key in RESOURCES:
            return redirect('tax_pages:resource', resource=key)
        return redirect(f'tax_pages:{key}')


class ResourcePage(TaxPage):
    template_name = 'tax_management/resource.html'

    def get_permission_required(self):
        spec = resource_for(self.kwargs['resource'])
        return (spec.permission('view'), spec.permission('add')) if self.request.method == 'POST' else (spec.permission('view'),)

    def show(self, form=None):
        key = self.kwargs['resource']
        spec = resource_for(key)
        records = self.page(spec.queryset(self.scope).order_by('-pk'))
        can_add = has_role_permissions(self.request.user, (spec.permission('add'),))
        if spec.model in (TaxRegistration, TaxWarehouse):
            can_add = can_add and all_warehouse_access(self.scope)
        if form is None and can_add:
            form = spec.form(scope=self.scope, actor=self.request.user)
        rows = [
            (record, [getattr(record, f'get_{name}_display', lambda: getattr(record, name))() for name in spec.columns])
            for record in records
        ]
        return self.render_to_response(self.get_context_data(
            page_label=spec.label, tax_key=key, form=form, records=records, rows=rows,
            headers=[spec.model._meta.get_field(name).verbose_name for name in spec.columns],
            can_activate=has_role_permissions(self.request.user, ('tax_management.activate_taxregistration',)),
        ))

    def get(self, request, resource):
        return self.show()

    def post(self, request, resource):
        spec = resource_for(resource)
        form = spec.form(request.POST, scope=self.scope, actor=request.user)
        if form.is_valid() and self.save_form(form, create_record, spec.model, dict(form.cleaned_data), request.user):
            messages.success(request, 'VAT record saved.')
            return redirect('tax_pages:resource', resource=resource)
        return self.show(form)


class RegistrationActivationPage(TaxPage):
    permission_required = ('tax_management.activate_taxregistration', 'tax_management.view_taxregistration')
    http_method_names = ['post']

    def post(self, request, pk):
        try:
            activate_registration(pk, request.user)
        except ValidationError as exc:
            details = exc.detail.values() if isinstance(exc.detail, dict) else [exc.detail]
            messages.error(request, ' '.join(str(message) for errors in details for message in errors))
        else:
            messages.success(request, 'VAT registration activated.')
        return redirect('tax_pages:resource', resource='registrations')


class DocumentsPage(TaxPage):
    permission_required = DOCUMENT_VIEW
    template_name = 'tax_management/documents.html'

    def get_context_data(self, **kwargs):
        records = document_within(self.scope)
        kind = self.request.GET.get('kind', '')
        if kind in TaxDocument.Kind.values:
            records = records.filter(kind=kind)
        return super().get_context_data(page_label='VAT documents', tax_key='documents', records=self.page(records),
                                        kind=kind, kinds=TaxDocument.Kind.choices, **kwargs)


class DocumentPage(TaxPage):
    permission_required = DOCUMENT_VIEW
    template_name = 'tax_management/document.html'

    def get(self, request, pk):
        return self.show(get_object_or_404(document_within(self.scope), pk=pk))

    def show(self, document, form=None):
        credit = getattr(document, 'credit', None)
        if form is None and document.kind == TaxDocument.Kind.PURCHASE and (not credit or not credit.claimed) and has_role_permissions(
            self.request.user, ('tax_management.add_inputtaxcredit',),
        ):
            form = InputCreditForm(scope=self.scope, document=document, instance=credit)
        certificates = document.certificates.all() if has_role_permissions(
            self.request.user, ('tax_management.view_withholdingcertificate',),
        ) else ()
        return self.render_to_response(self.get_context_data(page_label=document.number, tax_key='documents',
                                                               document=document, credit=credit, form=form,
                                                               certificates=certificates))

    def post(self, request, pk):
        if not has_role_permissions(request.user, ('tax_management.add_inputtaxcredit',)):
            raise PermissionDenied
        document = get_object_or_404(document_within(self.scope), pk=pk, kind=TaxDocument.Kind.PURCHASE)
        form = InputCreditForm(request.POST, scope=self.scope, document=document)
        if form.is_valid() and self.save_form(form, verify_credit, pk, dict(form.cleaned_data), request.user):
            messages.success(request, 'Input VAT review saved.')
            return redirect('tax_pages:document', pk=pk)
        return self.show(document, form)


class DocumentPDFPage(DocumentPage):
    http_method_names = ['get', 'head']

    def get(self, request, pk):
        document = get_object_or_404(document_within(self.scope), pk=pk)
        data = {'company': document.snapshot['company'], 'record': document}
        try:
            content = render_pdf(data, 'tax_management/document_pdf.html')
        except APIException as exc:
            messages.error(request, str(exc.detail))
            return redirect('tax_pages:document', pk=pk)
        return FileResponse(BytesIO(content), as_attachment=True, filename=f'{document.number}.pdf',
                            content_type='application/pdf')


class SupplierInvoicePage(TaxPage):
    permission_required = PURCHASE_VIEW
    template_name = 'tax_management/supplier_invoice.html'

    def has_permission(self):
        return super().has_permission() and may_edit_supplier_invoice(self.request.user)

    def get_order(self, pk):
        order = get_object_or_404(scoped_queryset(invoice_purchases(), self.scope), pk=pk)
        invoice = getattr(order, 'supplier_tax_invoice', None)
        permission = INVOICE_ACCESS[1 if invoice else 0]
        if not has_role_permissions(self.request.user, (permission,)):
            raise PermissionDenied
        return order, invoice

    def show(self, *, form, order=None):
        return self.render_to_response(self.get_context_data(page_label='Supplier invoice' if order else 'Supplier invoices',
                                                               tax_key='supplier-invoices', form=form, order=order))

    def get(self, request, pk=None):
        if pk is None:
            return self.show(form=SupplierPurchaseForm(scope=self.scope))
        order, invoice = self.get_order(pk)
        form = SupplierInvoiceForm(instance=invoice, scope=self.scope, settle_completed=order.is_received)
        return self.show(form=form, order=order)

    def post(self, request, pk=None):
        if pk is None:
            form = SupplierPurchaseForm(request.POST, scope=self.scope)
            if form.is_valid():
                return redirect('tax_pages:supplier-invoice', pk=form.cleaned_data['purchase'].pk)
            return self.show(form=form)
        order, invoice = self.get_order(pk)
        form = SupplierInvoiceForm(request.POST, instance=invoice, scope=self.scope, settle_completed=order.is_received)
        if form.is_valid() and self.save_form(form, save_supplier_invoice, pk, dict(form.cleaned_data), request.user):
            messages.success(request, 'Supplier invoice saved.')
            return redirect('purchase_pages:purchase-detail', pk=pk)
        return self.show(form=form, order=order)


class PeriodPage(TaxPage):
    permission_required = ('tax_management.view_taxperiod',)
    template_name = 'tax_management/period.html'

    def get_period(self, pk):
        return get_object_or_404(TaxPeriod.objects.select_related('registration'), pk=pk,
                                 registration__in=registration_scope(self.scope))

    def show(self, period, form=None):
        if form is None and period.closed_at and not period.filing_reference and has_role_permissions(
            self.request.user, ('tax_management.file_taxperiod',),
        ):
            form = FilingForm(scope=self.scope)
        return self.render_to_response(self.get_context_data(
            page_label=period.get_return_form_display(), tax_key='periods', period=period, form=form,
            totals=period.closing_totals if period.closed_at else period_totals(period), settlements=settlement_totals(period),
            can_close=has_role_permissions(self.request.user, ('tax_management.close_taxperiod',)),
            amendments=period.filing_amendments.all() if has_role_permissions(
                self.request.user, ('tax_management.view_taxfilingamendment',),
            ) else (),
        ))

    def get(self, request, pk):
        return self.show(self.get_period(pk))

    def post(self, request, pk):
        period = self.get_period(pk)
        if request.POST.get('action') == 'close':
            try:
                close_period(period, request.user)
            except ValidationError as exc:
                messages.error(request, ' '.join(str(value) for value in exc.detail.values()))
                return self.show(period)
            messages.success(request, 'VAT period closed.')
        else:
            if not has_role_permissions(request.user, ('tax_management.file_taxperiod',)):
                raise PermissionDenied
            form = FilingForm(request.POST, scope=self.scope)
            if not form.is_valid() or not self.save_form(form, file_period, period, dict(form.cleaned_data), request.user):
                return self.show(period, form)
            messages.success(request, 'Filing evidence saved.')
        return redirect('tax_pages:period', pk=pk)


class PeriodExportPage(PeriodPage):
    permission_required = (*PeriodPage.permission_required, *DOCUMENT_VIEW)
    http_method_names = ['get', 'head']

    def get(self, request, pk):
        period = self.get_period(pk)
        register = request.GET.get('register', '6.2.1')
        if register not in ('6.1', '6.2', '6.2.1'):
            raise Http404('VAT register not found.')
        documents = period.documents.order_by('tax_date', 'pk')
        if register == '6.1':
            documents = documents.filter(kind__in=(TaxDocument.Kind.PURCHASE, TaxDocument.Kind.PURCHASE_RETURN))
        elif register == '6.2':
            documents = documents.filter(kind__in=(TaxDocument.Kind.SALE, TaxDocument.Kind.SALE_RETURN))

        def rows():
            for document in documents.iterator():
                for row in document.snapshot['rows']:
                    yield (document.tax_date, document.number, document.get_kind_display(), csv_text(document.source_number),
                           csv_text(document.supplier_invoice), csv_text(document.snapshot['party']['name']),
                           csv_text(document.snapshot['party']['bin']), csv_text(row['name']),
                           csv_text(row['classification_code']), row['classification'], row['quantity'], row['rate'],
                           document.currency, row['net'], row['tax'], row['total'], row['base_tax'])

        columns = ('VAT date', 'VAT number', 'Document type', 'Order reference', 'Supplier invoice', 'Party', 'BIN',
                   'Item', 'HS or service code', 'Classification', 'Quantity', 'Rate', 'Currency', 'Net', 'VAT',
                   'Gross', 'Base currency VAT')
        return csv_response(f'vat-{register}-register-data-{period.starts_on}.csv', columns, rows())
