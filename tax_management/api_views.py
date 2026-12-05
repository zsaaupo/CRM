from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from common.views import BaseAPIMixin, BasePagination, ConcurrencyConflictMixin
from purchase.models import PurchaseOrder
from warehouse.scope import scoped_queryset, warehouse_scope

from .forms import FilingForm, InputCreditForm, SupplierInvoiceForm
from .models import SupplierInvoice, TaxDocument, TaxPeriod
from .permissions import registration_scope
from .resources import resource_for
from .services.operations import (
    activate_registration, close_period, create_record, document_within, file_period, period_totals, save_supplier_invoice,
    settlement_totals, verify_credit,
)


class TaxBusy(APIException):
    status_code = 409
    default_detail = 'VAT records are being updated. Please retry.'
    default_code = 'tax_busy'


def validated_form(form):
    if not form.is_valid():
        raise ValidationError({field: [entry['message'] for entry in errors]
                               for field, errors in form.errors.get_json_data().items()})
    return dict(form.cleaned_data)


def record_data(record, fields):
    return {'id': record.pk, **{name: getattr(record, record._meta.get_field(name).attname) for name in fields}}


class TaxDocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = TaxDocument
        fields = ('id', 'number', 'kind', 'source_number', 'tax_date', 'registration', 'warehouse', 'period',
                  'currency', 'exchange_rate', 'net_amount', 'tax_amount', 'total', 'base_tax', 'supplier_invoice')


@method_decorator(never_cache, name='dispatch')
class TaxAPIView(ConcurrencyConflictMixin, BaseAPIMixin, APIView):
    role_permissions_only = True
    busy_exception = TaxBusy

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.scope = warehouse_scope(request.user)

    def paginate(self, records, render):
        paginator = BasePagination()
        page = paginator.paginate_queryset(records, self.request, view=self)
        return paginator.get_paginated_response([render(record) for record in page])


class ResourceAPIView(TaxAPIView):
    http_method_names = ['get', 'post', 'head', 'options']

    @property
    def resource(self):
        return resource_for(self.kwargs['resource'])

    @property
    def required_permissions(self):
        return {'GET': (self.resource.permission('view'),), 'POST': (self.resource.permission('add'),)}

    def get(self, request, resource):
        config = self.resource
        return self.paginate(config.queryset(self.scope).order_by('-pk'), lambda row: record_data(row, config.columns))

    def post(self, request, resource):
        config = self.resource
        values = validated_form(config.form(request.data, scope=self.scope, actor=request.user))
        record = create_record(config.model, values, request.user)
        return Response({'message': 'VAT record saved.', 'record': record_data(record, config.columns)},
                        status=status.HTTP_201_CREATED)


class DocumentListAPIView(TaxAPIView):
    http_method_names = ['get', 'head', 'options']
    required_permissions = ('tax_management.view_taxdocument',)

    def get(self, request):
        documents = document_within(self.scope)
        if kind := request.query_params.get('kind'):
            if kind not in TaxDocument.Kind.values:
                raise ValidationError({'kind': 'Choose a valid VAT document type.'})
            documents = documents.filter(kind=kind)
        return self.paginate(documents, lambda record: TaxDocumentSerializer(record).data)


class DocumentDetailAPIView(TaxAPIView):
    http_method_names = ['get', 'head', 'options']
    required_permissions = ('tax_management.view_taxdocument',)

    def get(self, request, pk):
        document = get_object_or_404(document_within(self.scope), pk=pk)
        return Response({**TaxDocumentSerializer(document).data, 'snapshot': document.snapshot})


class CreditAPIView(TaxAPIView):
    http_method_names = ['post', 'options']
    required_permissions = ('tax_management.view_taxdocument', 'tax_management.add_inputtaxcredit')

    def post(self, request, pk):
        document = get_object_or_404(document_within(self.scope), pk=pk, kind=TaxDocument.Kind.PURCHASE)
        values = validated_form(InputCreditForm(request.data, scope=self.scope, document=document))
        record = verify_credit(pk, values, request.user)
        return Response({'message': 'Input VAT credit reviewed.', 'id': record.pk}, status=status.HTTP_201_CREATED)


class SupplierInvoiceAPIView(TaxAPIView):
    http_method_names = ['get', 'put', 'head', 'options']
    required_permissions = {'GET': ('purchase.view_purchaseorder', 'tax_management.view_supplierinvoice'),
                            'PUT': ('purchase.view_purchaseorder',)}

    def get(self, request, pk):
        purchases = scoped_queryset(PurchaseOrder.objects.all(), self.scope)
        record = get_object_or_404(SupplierInvoice, purchase__in=purchases, purchase_id=pk)
        return Response(record_data(record, (*SupplierInvoiceForm.Meta.fields, 'purchase')))

    def put(self, request, pk):
        values = validated_form(SupplierInvoiceForm(request.data, scope=self.scope))
        record = save_supplier_invoice(pk, values, request.user)
        return Response({'message': 'Supplier invoice saved.', 'id': record.pk})


class ActivateAPIView(TaxAPIView):
    http_method_names = ['post', 'options']
    required_permissions = ('tax_management.activate_taxregistration',)

    def post(self, request, pk):
        record = activate_registration(pk, request.user)
        return Response({'message': 'VAT registration activated.', 'id': record.pk})


class PeriodAPIView(TaxAPIView):
    http_method_names = ['get', 'post', 'head', 'options']

    @property
    def required_permissions(self):
        permissions = {'close': 'close_taxperiod', 'file': 'file_taxperiod'}
        action = self.kwargs.get('action')
        if action and action not in permissions:
            raise Http404('VAT period action not found.')
        post = (f'tax_management.{permissions[action]}',) if action else ()
        return {'GET': ('tax_management.view_taxperiod',), 'POST': post}

    def get_period(self, pk):
        return get_object_or_404(TaxPeriod, pk=pk, registration__in=registration_scope(self.scope))

    def get(self, request, pk, action=None):
        if action:
            raise Http404('VAT period not found.')
        period = self.get_period(pk)
        fields = ('registration', 'starts_on', 'ends_on', 'due_on', 'return_form', 'closed_at', 'filed_on', 'filing_reference')
        totals = period.closing_totals if period.closed_at else period_totals(period)
        return Response({**record_data(period, fields), 'totals': {key: str(value) for key, value in totals.items()},
                         'settlements': {key: str(value) for key, value in settlement_totals(period).items()}})

    def post(self, request, pk, action=None):
        period = self.get_period(pk)
        if action == 'close':
            close_period(period, request.user)
            return Response({'message': 'VAT period closed.'})
        values = validated_form(FilingForm(request.data, scope=self.scope))
        file_period(period, values, request.user)
        return Response({'message': 'VAT filing evidence recorded.'})
