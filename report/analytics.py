from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Count, F, Model, Q, Sum
from django.urls import reverse
from django.utils import timezone

from accounting.models import AccountTransaction
from accounting.services import sale_total_in_base_currency
from accounting.services.reports import VOUCHERS
from people.models import Party
from purchase.models import PurchaseOrder
from sale.models import MONEY_PRECISION, Chalan, GiftCardTransaction, SalesOrder, SalesOrderItem, SalesReturnItem
from warehouse.models import Stock
from warehouse.scope import scoped_queryset

from .analytics_catalog import ANALYTICS_REPORTS, PURCHASE_VIEW, SALES_VIEW
from .models import DailySalesObjective, ProductExpiryLot


ZERO = Decimal('0.00')
CURRENCY = settings.INVENTORY_BASE_CURRENCY
SALE_DETAIL = ('sale_pages:sale-detail', (*SALES_VIEW, 'sale.view_salesorderitem'))
PURCHASE_DETAIL = ('purchase_pages:purchase-detail', (*PURCHASE_VIEW, 'purchase.view_purchaseorderitem'))


@dataclass
class Row:
    cells: tuple
    url: str = ''

    def __post_init__(self):
        self.cells = tuple(str(cell) if isinstance(cell, Model) else cell for cell in self.cells)


@dataclass
class Report:
    columns: tuple = ()
    rows: tuple | list = ()
    totals: tuple = ()
    chart_title: str = ''
    points: tuple | list = ()
    chart_unit: str = ''
    note: str = ''


def base_amount(amount, rate):
    with localcontext() as context:
        context.prec = 50
        return (amount * rate).quantize(MONEY_PRECISION, rounding=ROUND_HALF_UP)


def order_value(order):
    if isinstance(order, SalesOrder):
        return sale_total_in_base_currency(order)
    return base_amount(order.grand_total, order.exchange_rate)


class ReportData:
    def __init__(self, access, filters, spec):
        self.access = access
        self.filters = filters
        self.spec = spec

    def scoped(self, rows, lookup='warehouse_id'):
        rows = scoped_queryset(rows, self.access.scope, lookup)
        if warehouse := self.filters.get('warehouse'):
            rows = rows.filter(**{lookup: warehouse.pk})
        return rows

    def period(self, rows, field='order_date'):
        if start := self.filters.get('start_date'):
            rows = rows.filter(**{f'{field}__gte': start})
        if end := self.filters.get('end_date', self.filters.get('as_of')):
            rows = rows.filter(**{f'{field}__lte': end})
        return rows

    def search(self, rows, *fields):
        if term := self.filters.get('q'):
            query = Q()
            for field in fields:
                query |= Q(**{f'{field}__icontains': term})
            return rows.filter(query)
        return rows

    def data(self):
        return getattr(self, self.spec.builder)()

    def sales_orders(self):
        return self.period(self.scoped(SalesOrder.objects.filter(is_completed=True)))

    def purchase_orders(self):
        return self.period(self.scoped(PurchaseOrder.objects.filter(is_received=True)))

    def summary(self):
        rows = []
        period = {key: self.filters[key] for key in ('start_date', 'end_date')}
        if warehouse := self.filters.get('warehouse'):
            period['warehouse'] = warehouse.pk

        def report_link(key, filters):
            return f'{reverse(f"report_pages:{key}")}?{urlencode(filters)}'

        if self.access.has(SALES_VIEW):
            sales = self.sales_orders().prefetch_related('items')
            amount = sum((order_value(order) for order in sales.iterator(chunk_size=200)), ZERO)
            rows.append(Row(('Completed sales', sales.count(), amount), report_link('sale', period)))
        if self.access.has(PURCHASE_VIEW):
            purchases = self.purchase_orders().prefetch_related('items')
            amount = sum((order_value(order) for order in purchases.iterator(chunk_size=200)), ZERO)
            rows.append(Row(('Received purchases', purchases.count(), amount), report_link('purchase', period)))
        if self.access.payment_sources:
            totals = self.payment_entries().order_by().values('direction').annotate(count=Count('pk'), total=Sum('amount'))
            for total in totals:
                direction = AccountTransaction.Direction(total['direction']).label
                rows.append(Row((f'Posted payment {direction.lower()}', total['count'], total['total']),
                                report_link('payment', period)))
        cutoff = {'as_of': period['end_date']}
        if warehouse:
            cutoff['warehouse'] = warehouse.pk
        for key, label in [('customer-due', 'Customer balances due'), ('supplier-due', 'Supplier balances due')]:
            spec = ANALYTICS_REPORTS[key]
            if self.access.can_open(spec):
                data = ReportData(self.access, {'as_of': cutoff['as_of'], 'warehouse': warehouse}, spec).data()
                rows.append(Row((label, len(data.rows), data.totals[0][1]), report_link(key, cutoff)))
        return Report(('Measure', 'Records', f'Amount ({CURRENCY})'), rows,
                      note='Orders use their order date. Payments use their posting date. Due balances use the end date as their cutoff.')

    def order_rows(self, queryset, party, detail):
        rows = []
        total = ZERO
        route, permission = detail
        link = self.access.has(permission)
        for order in queryset.select_related(party, 'warehouse').prefetch_related('items').iterator(chunk_size=200):
            value = order_value(order)
            total += value
            rows.append(Row((order.order_number, order.order_date, getattr(order, party), order.warehouse,
                             order.currency_id, value), reverse(route, args=[order.pk]) if link else ''))
        return Report(('Order', 'Order date', party.title(), 'Warehouse', 'Order currency', f'Total ({CURRENCY})'),
                      rows, ((f'Total ({CURRENCY})', total),), note='Amounts use the exchange rate saved on each order.')

    def sales(self):
        return self.order_rows(self.search(self.sales_orders(), 'order_number', 'customer__name'), 'customer', SALE_DETAIL)

    def purchases(self):
        return self.order_rows(self.search(self.purchase_orders(), 'order_number', 'supplier__name'), 'supplier', PURCHASE_DETAIL)

    def sales_trend(self):
        return self.order_trend(self.sales_orders(), 'Sales')

    def purchases_trend(self):
        return self.order_trend(self.purchase_orders(), 'Purchases')

    def order_trend(self, orders, label):
        monthly = self.filters.get('interval', self.spec.interval) == 'month'
        totals = defaultdict(lambda: ZERO)
        counts = defaultdict(int)
        for order in orders.prefetch_related('items').iterator(chunk_size=200):
            bucket = order.order_date.replace(day=1) if monthly else order.order_date
            totals[bucket] += order_value(order)
            counts[bucket] += 1
        start, end = self.filters['start_date'], self.filters['end_date']
        current = start.replace(day=1) if monthly else start
        rows, points = [], []
        while current <= end:
            tag = current.strftime('%b %Y' if monthly else '%d %b %Y')
            rows.append(Row((tag, counts[current], totals[current])))
            points.append((tag, totals[current]))
            if monthly:
                if current.year == end.year and current.month == end.month:
                    break
                next_month = current.month % 12 + 1
                current = current.replace(year=current.year + (next_month == 1), month=next_month)
            else:
                if current == end:
                    break
                current += timedelta(days=1)
        return Report(('Month' if monthly else 'Day', 'Orders', f'Total ({CURRENCY})'), rows,
                      (('Orders', sum(counts.values())), (f'Total ({CURRENCY})', sum(totals.values(), ZERO))),
                      f'{label} by {"month" if monthly else "day"}', points, CURRENCY,
                      'Based on order dates for completed sales or received purchases, before returns.')

    def best_sellers(self):
        lines = SalesOrderItem.objects.filter(sales_order__in=self.sales_orders())
        returned = self.period(self.scoped(SalesReturnItem.objects.filter(sales_return__is_completed=True),
                                          'sales_return__sales_order__warehouse_id'), 'sales_return__return_date')
        returned = self.search(returned, 'sales_order_item__product__sku', 'sales_order_item__product__name')
        lines = self.search(lines, 'product__sku', 'product__name')
        if unit := self.filters.get('unit'):
            lines = lines.filter(unit=unit)
            returned = returned.filter(sales_order_item__unit=unit)
        totals = defaultdict(lambda: [ZERO, ZERO])

        def add(line, quantity):
            key = (line.product.sku, line.product.name, line.unit.name)
            totals[key][0] += quantity
            with localcontext() as context:
                context.prec = 50
                totals[key][1] += base_amount(line.line_total * quantity / line.quantity, line.sales_order.exchange_rate)

        for line in lines.select_related('product', 'unit', 'sales_order').iterator(chunk_size=300):
            add(line, line.quantity)
        for item in returned.select_related('sales_order_item__product', 'sales_order_item__unit',
                                            'sales_order_item__sales_order').iterator(chunk_size=300):
            add(item.sales_order_item, -item.quantity)
        quantity_rank = self.filters['metric'] == 'quantity'
        ranked = sorted(totals.items(), key=lambda result: (-result[1][0 if quantity_rank else 1], result[0]))
        points = [(sku, amounts[0 if quantity_rank else 1]) for (sku, _, _), amounts in ranked[:12]]
        return Report(('SKU', 'Product', 'Unit', 'Net units sold', f'Net sales ({CURRENCY})'),
                      [Row((*key, *amounts)) for key, amounts in ranked],
                      chart_title='Top 12 SKUs by net units' if quantity_rank else 'Top 12 SKUs by net sales',
                      points=points, chart_unit=unit.name if quantity_rank else CURRENCY,
                      note='Completed returns are subtracted on their return date. Sales value includes line tax and excludes shipping.')

    def chalans(self):
        records = self.period(self.scoped(Chalan.objects.all()), 'chalan_date')
        records = self.search(records, 'chalan_number', 'customer__name', 'delivery__tracking_number')
        rows, counts = [], defaultdict(int)
        can_link = self.access.has(('sale.view_chalanitem',))
        for record in records.select_related('customer', 'warehouse', 'delivery__courier').iterator(chunk_size=200):
            delivery = getattr(record, 'delivery', None)
            status = delivery.get_status_display() if delivery else 'Unassigned'
            counts[status] += 1
            rows.append(Row((record.chalan_number, record.chalan_date, record.customer, record.warehouse,
                             delivery.courier if delivery else None, status),
                            reverse('sale_pages:chalan-detail', args=[record.pk]) if can_link else ''))
        return Report(('Challan', 'Date', 'Customer', 'Warehouse', 'Courier', 'Delivery status'), rows,
                      (('Challans', len(rows)),), 'Challans by delivery status', sorted(counts.items()))

    def payment_entries(self):
        entries = self.scoped(AccountTransaction.objects.all(), 'account__warehouse_id')
        entries = self.period(entries, 'date').filter(self.access.payment_filter())
        if account := self.filters.get('account'):
            entries = entries.filter(account=account)
        return self.search(entries, 'account__name', *(f'{field}__reference' for field in VOUCHERS if field != 'transfer'))

    def payments(self):
        fields = tuple(field for field in VOUCHERS if field != 'transfer')
        totals = defaultdict(lambda: ZERO)
        counts = defaultdict(int)
        rows = []
        for entry in self.payment_entries().select_related('account', *fields).order_by('-date', '-pk').iterator(chunk_size=300):
            field = next(field for field in fields if getattr(entry, f'{field}_id'))
            payment = getattr(entry, field)
            source = payment.type_label if field not in ('income_payment', 'expense_payment') else (
                'Income payment' if field == 'income_payment' else 'Expense payment')
            totals[entry.direction] += entry.amount
            counts[source] += 1
            rows.append(Row((entry.date, f'{VOUCHERS[field]}-{payment.pk}', source, payment.reference,
                             entry.account.name, entry.get_direction_display(), entry.amount)))
        return Report(('Date', 'Voucher', 'Payment type', 'Reference', 'Account', 'Direction', f'Amount ({CURRENCY})'),
                      rows, ((f'Inflow ({CURRENCY})', totals['inflow']), (f'Outflow ({CURRENCY})', totals['outflow'])),
                      'Share of payment entries by type', sorted(counts.items()), note='Includes posted ledger payments and refunds.')

    def stock(self):
        rows = self.scoped(Stock.objects.select_related('product__unit', 'product__category', 'warehouse'))
        return self.search(rows, 'product__sku', 'product__name').order_by('product__name', 'warehouse__name', 'pk')

    def products(self):
        rows = [Row((item.product.sku, item.product.name, item.product.category, item.warehouse.name, item.quantity,
                     item.product.unit, item.product.currency_id, item.product.cost_price, item.product.sale_price),
                    reverse('warehouse_pages:stock-detail', args=[item.pk])) for item in self.stock()]
        return Report(('SKU', 'Product', 'Category', 'Warehouse', 'On hand', 'Unit', 'Currency', 'Unit cost', 'Sale price'),
                      rows, note='Shows the current stock record for each SKU and warehouse.')

    def stock_alerts(self):
        stocks = self.stock()
        threshold = self.filters['threshold']
        if threshold is None:
            stocks = stocks.filter(quantity__lte=F('report_threshold__quantity')).select_related('report_threshold')
        else:
            stocks = stocks.filter(quantity__lte=threshold)
        return Report(('SKU', 'Product', 'Warehouse', 'On hand', 'Unit', 'Threshold'), [
            Row((stock.product.sku, stock.product.name, stock.warehouse.name, stock.quantity, stock.product.unit,
                 stock.report_threshold.quantity if threshold is None else threshold),
                reverse('warehouse_pages:stock-detail', args=[stock.pk])) for stock in stocks
        ], note='Set a quantity threshold here or save stock thresholds in Django admin. The report includes quantities at or below the threshold.')

    def expiry(self):
        today = timezone.localdate()
        lots = self.scoped(ProductExpiryLot.objects.filter(
            quantity__gt=0, expiry_date__lte=self.filters['expiry_through'],
        ), 'stock__warehouse_id')
        lots = self.search(lots, 'stock__product__sku', 'stock__product__name', 'lot_number')
        return Report(('SKU', 'Product', 'Warehouse', 'Lot', 'Expiry', 'Registered quantity', 'Unit', 'Status'), [
            Row((lot.stock.product.sku, lot.stock.product.name, lot.stock.warehouse.name, lot.lot_number,
                 lot.expiry_date, lot.quantity, lot.stock.product.unit, 'Expired' if lot.expiry_date < today else 'Upcoming'))
            for lot in lots.select_related('stock__product__unit', 'stock__warehouse')
        ], note='Quantities come from the lot records maintained in Django admin.')

    def party_activity(self, orders, relation, label):
        orders = self.search(orders, f'{relation}__name', f'{relation}__code')
        totals = defaultdict(lambda: [0, ZERO])
        details = {}
        for order in orders.select_related(relation).prefetch_related('items').iterator(chunk_size=200):
            party = getattr(order, relation)
            key = party.pk if party else None
            details[key] = party
            totals[key][0] += 1
            totals[key][1] += order_value(order)
        ranked = sorted(totals.items(), key=lambda item: (-item[1][1], str(details[item[0]]).casefold()))
        rows, points = [], []
        for key, (count, amount) in ranked:
            party = details[key]
            name = party.name if party else f'Unspecified {relation}'
            url = reverse(f'people_pages:{relation}-detail', args=[key]) if party and not party.is_deleted else ''
            rows.append(Row((party.code if party else None, name, count, amount), url))
            points.append((name, amount))
        return Report(('Code', relation.title(), 'Orders', f'{label} ({CURRENCY})'), rows,
                      chart_title=f'Top 12 {relation}s by {label.lower()}', points=points[:12], chart_unit=CURRENCY)

    def customers(self):
        return self.party_activity(self.sales_orders(), 'customer', 'Sales')

    def suppliers(self):
        return self.party_activity(self.purchase_orders(), 'supplier', 'Purchases')

    def customer_groups(self):
        totals = defaultdict(lambda: [set(), 0, ZERO])
        labels = {None: 'Ungrouped'}
        orders = self.sales_orders().select_related('customer__report_group_membership__group').prefetch_related('items')
        for order in orders.iterator(chunk_size=200):
            membership = getattr(order.customer, 'report_group_membership', None)
            group = membership.group if membership else None
            key = group.pk if group else None
            if group:
                labels[key] = group.name
            if order.customer_id:
                totals[key][0].add(order.customer_id)
            totals[key][1] += 1
            totals[key][2] += order_value(order)
        ranked = sorted(totals, key=lambda key: (-totals[key][2], labels[key]))
        rows = [Row((labels[key], len(totals[key][0]), totals[key][1], totals[key][2])) for key in ranked]
        return Report(('Customer group', 'Customers', 'Orders', f'Sales ({CURRENCY})'), rows,
                      chart_title='Top 12 customer groups by sales', points=[(labels[key], totals[key][2]) for key in ranked[:12]],
                      chart_unit=CURRENCY, note='Groups reflect customers’ current assignments. Group memberships are maintained in Django admin.')

    def due(self, orders, relation, posting_key, direction, detail):
        orders = self.search(orders, 'order_number', f'{relation}__name')
        order_filter = {f'{posting_key}__in': orders.values('pk')}
        postings = self.scoped(AccountTransaction.objects.filter(
            date__lte=self.filters['as_of'], direction=direction, **order_filter,
        ), 'account__warehouse_id')
        paid = {entry[posting_key]: entry['total'] for entry in postings.order_by().values(posting_key).annotate(
            total=Sum('amount'),
        )}
        if relation == 'customer':
            tender = GiftCardTransaction.objects.filter(sale_id__in=orders.values('pk'), kind='redeem',
                                                       created_at__date__lte=self.filters['as_of'])
            for payment in tender.order_by().values('sale_id').annotate(total=Sum('amount')):
                key = payment['sale_id']
                paid[key] = paid.get(key, ZERO) + payment['total']
        rows, balance = [], ZERO
        route, permission = detail
        link = self.access.has(permission)
        for order in orders.select_related(relation, 'warehouse').prefetch_related('items').iterator(chunk_size=200):
            total = order_value(order)
            applied = paid.get(order.pk, ZERO)
            due = total - applied
            if due > 0:
                balance += due
                rows.append(Row((order.order_number, order.order_date, getattr(order, relation), order.warehouse,
                                 total, applied, due), reverse(route, args=[order.pk]) if link else ''))
        return Report(('Order', 'Order date', relation.title(), 'Warehouse', f'Total ({CURRENCY})',
                       f'Paid ({CURRENCY})', f'Outstanding ({CURRENCY})'), rows,
                      ((f'Outstanding ({CURRENCY})', balance),),
                      note='Includes currently completed or received orders dated by the cutoff, less payments posted through that date.')

    def customer_due(self):
        return self.due(self.sales_orders(), 'customer', 'sales_payment__sales_order_id', 'inflow', SALE_DETAIL)

    def supplier_due(self):
        return self.due(self.purchase_orders(), 'supplier', 'purchase_payment__purchase_order_id', 'outflow', PURCHASE_DETAIL)

    def daily_objectives(self):
        targets = self.period(self.scoped(DailySalesObjective.objects.select_related('warehouse')), 'date')
        actual = defaultdict(lambda: ZERO)
        for order in self.sales_orders().prefetch_related('items').iterator(chunk_size=200):
            actual[order.order_date, order.warehouse_id] += order_value(order)
        rows, points = [], []
        for target in targets:
            earned = actual[target.date, target.warehouse_id]
            percent = (earned / target.amount * 100).quantize(MONEY_PRECISION)
            rows.append(Row((target.date, target.warehouse.name, target.amount, earned, percent)))
            points.append((f'{target.date:%d %b} · {target.warehouse.name}', percent))
        return Report(('Date', 'Warehouse', f'Target ({CURRENCY})', f'Actual ({CURRENCY})', 'Target reached (%)'), rows,
                      chart_title='Target reached for the latest 12 objectives', points=points[:12], chart_unit='%',
                      note='Targets are configured per warehouse and day in Django admin. Actual sales use completed orders dated that day.')

    def users(self):
        orders = self.sales_orders().filter(pos_ticket__isnull=False, pos_ticket__cancelled=False)
        orders = self.search(orders, 'pos_ticket__cashier__username')
        totals = defaultdict(lambda: [0, ZERO])
        for order in orders.select_related('pos_ticket__cashier').prefetch_related('items').iterator(chunk_size=200):
            bucket = totals[order.pos_ticket.cashier.username]
            bucket[0] += 1
            bucket[1] += order_value(order)
        ranked = sorted(totals.items(), key=lambda item: (-item[1][1], item[0]))
        return Report(('Cashier username', 'Completed POS sales', f'Sales ({CURRENCY})'),
                      [Row((name, *values)) for name, values in ranked], chart_title='Top 12 cashiers by POS sales',
                      points=[(name, values[1]) for name, values in ranked[:12]], chart_unit=CURRENCY)

    def billers(self):
        parties = self.search(Party.objects.filter(is_biller=True), 'code', 'name', 'contact_person')
        return Report(('Code', 'Biller', 'Contact', 'City', 'Active'), [
            Row((party.code, party.name, party.contact_person, party.city, 'Yes' if party.is_active else 'No'),
                reverse('people_pages:biller-detail', args=[party.pk])) for party in parties
        ], note='Directory of parties assigned the biller role.')
