from django.db.models import Q
from django.shortcuts import get_object_or_404

from accounting.services import TRANSFER_VIEW

from ..models import WareHouse
from ..scope import scoped_queryset


FINANCE_COLUMNS = [
    ('id', 'Record'), ('date', 'Date'), ('category_name', 'Category'),
    ('payment_account_name', 'Account'), ('amount', 'Amount', 'price'), ('is_completed', 'Completed', 'boolean'),
]
TRANSFER_COLUMNS = [
    ('transfer_number', 'Transfer'), ('date', 'Date'), ('source_account_name', 'From'),
    ('destination_account_name', 'To'), ('amount', 'Amount', 'price'), ('reference', 'Reference'),
]

ACTIVITY_REPORT_SPECS = {
    'sales': ('Sales', ('sale.view_salesorder',), [
        ('order_number', 'Order'), ('order_date', 'Date'), ('customer_name', 'Customer'),
        ('grand_total', 'Total', 'price'), ('is_completed', 'Completed', 'boolean'),
    ]),
    'purchases': ('Purchases', ('purchase.view_purchaseorder',), [
        ('order_number', 'Order'), ('order_date', 'Date'), ('supplier_name', 'Supplier'),
        ('grand_total', 'Total', 'price'), ('is_received', 'Received', 'boolean'),
    ]),
    'sales-returns': ('Sales returns', ('sale.view_salesreturn',), [
        ('return_number', 'Return'), ('return_date', 'Date'),
        ('sales_order_number', 'Sale'), ('customer_name', 'Customer'), ('is_completed', 'Completed', 'boolean'),
    ]),
    'purchase-returns': ('Purchase returns', ('purchase.view_purchasereturn',), [
        ('return_number', 'Return'), ('return_date', 'Date'),
        ('purchase_order_number', 'Purchase'), ('supplier_name', 'Supplier'), ('is_completed', 'Completed', 'boolean'),
    ]),
    'expenses': ('Expenses', ('accounting.view_expense',), FINANCE_COLUMNS),
    'income': ('Income', ('accounting.view_income',), FINANCE_COLUMNS),
    'quotations': ('Quotations', ('sale.view_salesquotation',), [
        ('quotation_number', 'Quotation'), ('order_date', 'Date'),
        ('customer_name', 'Customer'), ('grand_total', 'Total', 'price'), ('status_name', 'Status'),
    ]),
    'stock-transfers': ('Warehouse transfers', ('warehouse.view_warehousetransfer',), [
        ('transfer_number', 'Transfer'), ('transfer_date', 'Date'),
        ('source_warehouse_name', 'From'), ('destination_warehouse_name', 'To'), ('is_completed', 'Completed', 'boolean'),
    ]),
    'fund-transfers': ('Fund transfers', TRANSFER_VIEW, TRANSFER_COLUMNS),
    'money-transfers': ('Money transfers', TRANSFER_VIEW, TRANSFER_COLUMNS),
}


def available_reports(scope):
    if scope is None:
        return ACTIVITY_REPORT_SPECS
    granted = {f'{app}.{code}' for app, code in scope.role.permissions.values_list('content_type__app_label', 'codename')}
    return {
        key: spec for key, spec in ACTIVITY_REPORT_SPECS.items()
        if granted.issuperset(spec[1])
    }


def activity_report_filter(scope, warehouse_id, warehouse_fields, activity_date, dates):
    warehouse = get_object_or_404(scoped_queryset(WareHouse.objects.only('pk'), scope, 'pk'), pk=warehouse_id)
    match = Q()
    for field in warehouse_fields:
        match |= Q(**{field: warehouse.pk})
    if 'start_date' in dates:
        match &= Q(**{f'{activity_date}__gte': dates['start_date']})
    if 'end_date' in dates:
        match &= Q(**{f'{activity_date}__lte': dates['end_date']})
    return match
