from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from account.permissions import has_role_permissions
from common.calculations import calculate_order_totals
from warehouse.scope import scoped_queryset, warehouse_scope

from ..models import TaxDirection, TaxDocument
from .pricing import apply_order_rules, registration_for


def trade_tax_details(user, queryset, pk, *, source, finalized, can_view_items):
    scope = warehouse_scope(user)
    if has_role_permissions(user, ('tax_management.view_taxdocument',)):
        doc_id = scoped_queryset(TaxDocument.objects.filter(**{f'{source}_id': pk}), scope).values_list('pk', flat=True).first()
        if doc_id:
            return {'tax_document_url': reverse('tax_pages:document', args=(doc_id,))}
    if not can_view_items:
        return {}
    order = scoped_queryset(queryset, scope).filter(pk=pk).first()
    if order is None:
        return {}
    if getattr(order, finalized):
        if source == 'purchase' and getattr(order, 'tax_receipt', None) and not getattr(order, 'taxdocument', None):
            context = {'tax_preview_error': 'Supplier VAT invoice awaiting review.'}
            if has_role_permissions(user, ('tax_management.add_supplierinvoice',)):
                context['supplier_invoice_url'] = reverse('tax_pages:supplier-invoice', args=(pk,))
            return context
        return {}
    today = timezone.localdate()
    registration = registration_for(order.warehouse_id, today)
    if not registration:
        return {}
    items = list(order.items.all())
    if not items:
        return {}
    is_purchase = source == 'purchase'
    invoice = getattr(order, 'supplier_tax_invoice', None) if is_purchase else None
    context = {'tax_preview_currency': order.currency_id}
    if is_purchase and order.supplier_id and has_role_permissions(
        user, (f'tax_management.{"change" if invoice else "add"}_supplierinvoice',),
    ):
        context['supplier_invoice_url'] = reverse('tax_pages:supplier-invoice', args=(pk,))
    try:
        direction = TaxDirection.PURCHASE if is_purchase else TaxDirection.SALE
        apply_order_rules(order, items, registration=registration, direction=direction,
                          date=invoice.invoice_date if invoice else today)
    except ValidationError as exc:
        context['tax_preview_error'] = ' '.join(str(message) for messages in exc.detail.values() for message in messages)
        return context
    subtotal, tax, total = calculate_order_totals(order, items=items)
    context['tax_preview'] = (subtotal + order.shipping_net, tax, total)
    return context
