from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Count, Min, Sum
from django.utils import formats

from accounting.models import AccountTransaction, FinancialAccount
from accounting.services import SALES_PAYMENT_VIEW, sale_total_in_base_currency
from report.analytics_access import ReportAccess
from report.analytics_catalog import SALES_VIEW
from sale.models import GiftCardTransaction, SalesOrder
from warehouse.models import WareHouse
from warehouse.scope import scoped_queryset


VIEWS = {
    'overview': 'Executive Overview',
    'risk': 'Recovery & Risk',
    'customers': 'Customer League Table',
}
ZERO = Decimal('0')


@dataclass
class Totals:
    orders: int = 0
    invoiced: Decimal = ZERO
    collected: Decimal = ZERO

    @property
    def outstanding(self):
        return self.invoiced - self.collected

    @property
    def rate(self):
        return self.collected * 100 / self.invoiced if self.invoiced else None

    def add(self, invoiced, collected):
        self.orders += 1
        self.invoiced += invoiced
        self.collected += collected


def amount(value, places=0):
    return '—' if value is None else formats.number_format(value, decimal_pos=places, force_grouping=True)


def rate(value):
    return '—' if value is None else f'{amount(value, 1)}%'


def card(label, value, detail, tone):
    return {'label': label, 'value': value, 'detail': detail, 'tone': tone}


def chart(key, title, detail, kind, data, *, wide=False, unit='count', series=(), available=True):
    return {
        'key': key, 'title': title, 'detail': detail, 'kind': kind, 'data': data,
        'wide': wide, 'unit': unit, 'series': series, 'available': available,
    }


def posted_tender(orders, scope, cutoff):
    paid = defaultdict(Decimal)
    methods = Counter()
    postings = scoped_queryset(AccountTransaction.objects.filter(
        sales_payment__sales_order__in=orders, direction=AccountTransaction.Direction.INFLOW, date__lte=cutoff,
    ), scope, 'account__warehouse_id')
    for order_id, method, value in postings.order_by().values_list(
        'sales_payment__sales_order_id', 'sales_payment__method',
    ).annotate(value=Sum('amount')).iterator(chunk_size=500):
        paid[order_id] += value
        methods[dict(FinancialAccount.Type.choices).get(method, method)] += value
    gift_cards = GiftCardTransaction.objects.filter(sale__in=orders, kind='redeem', created_at__date__lte=cutoff)
    for order_id, value in gift_cards.order_by().values_list('sale_id').annotate(value=Sum('amount')).iterator(chunk_size=500):
        paid[order_id] += value
        methods['Gift card'] += value
    return paid, methods


def quarter(day):
    return day.year * 4 + (day.month - 1) // 3


class SalesDashboard:
    def __init__(self, orders, scope, can_collect, cutoff, year, view):
        self.cutoff = cutoff
        self.can_collect = can_collect
        self.year = year
        self.total = Totals()
        self.quarters = defaultdict(Totals)
        self.warehouses = defaultdict(Totals)
        self.customers = defaultdict(Totals)
        self.annual = defaultdict(lambda: [ZERO, ZERO, ZERO])
        self.payment_status = Counter()
        self.payment_methods = Counter()
        self.open_count = 0
        self.age_days = 0

        selected = orders.filter(order_date__year=year) if year else orders
        completed = selected.filter(is_completed=True)
        self.order_status = (
            selected.order_by().values_list('status__name').annotate(total=Count('pk')) if view == 'overview' else ()
        )

        if can_collect:
            paid, self.payment_methods = posted_tender(completed, scope, cutoff)
        else:
            paid = {}
        start_year = max(1, cutoff.year - 4)
        completed = completed.select_related('customer', 'warehouse').prefetch_related('items')
        for order in completed.iterator(chunk_size=300):
            invoiced = sale_total_in_base_currency(order)
            collected = min(invoiced, paid.get(order.pk, ZERO))
            self.total.add(invoiced, collected)
            if view == 'overview':
                self.quarters[quarter(order.order_date)].add(invoiced, collected)
            warehouse = str(order.warehouse) if order.warehouse_id else 'Unassigned'
            self.warehouses[order.warehouse_id, warehouse].add(invoiced, collected)
            if order.customer_id:
                self.customers[order.customer_id, order.customer.name].add(invoiced, collected)
            balance = invoiced - collected
            if can_collect and view == 'overview' and not year and order.order_date.year >= start_year:
                self.add_annual(order.order_date.year, collected, balance)
            if balance > ZERO:
                self.open_count += 1
                self.age_days += (cutoff - order.order_date).days
            if can_collect and view == 'risk':
                payment_state = 'Paid' if balance == ZERO else 'Partially paid' if collected else 'Unpaid'
                self.payment_status[payment_state] += invoiced

        if can_collect and view == 'overview' and year:
            annual_orders = orders.filter(is_completed=True, order_date__gte=date(start_year, 1, 1))
            annual_paid, _ = posted_tender(annual_orders, scope, cutoff)
            annual_rows = annual_orders.prefetch_related('items').iterator(chunk_size=300)
            for order in annual_rows:
                invoiced = sale_total_in_base_currency(order)
                collected = min(invoiced, annual_paid.get(order.pk, ZERO))
                self.add_annual(order.order_date.year, collected, invoiced - collected)

    def add_annual(self, year, collected, outstanding):
        annual = self.annual[year]
        annual[0] += collected
        annual[1 if collected else 2] += outstanding

    def overview(self):
        total = self.total
        can_collect = self.can_collect
        currency = settings.INVENTORY_BASE_CURRENCY
        status = sorted(self.order_status, key=lambda entry: (-entry[1], entry[0]))
        last = quarter(self.cutoff)
        first = self.year * 4 if self.year else max(last - 11, min(self.quarters, default=last))
        trend = []
        if self.quarters:
            for key in range(first, last + 1):
                entry = self.quarters[key]
                trend.append((f'Q{key % 4 + 1} ’{key // 4 % 100:02}', entry.invoiced, entry.collected, entry.orders))
        invoiced_by_warehouse = sorted(((name, row.invoiced) for (_, name), row in self.warehouses.items()),
                                       key=lambda entry: (-entry[1], entry[0]))[:8]
        warehouse_rates = sorted(((name, row.rate) for (_, name), row in self.warehouses.items() if row.rate is not None),
                                 key=lambda entry: (-entry[1], entry[0]))[:8]
        annual = [(str(year), *self.annual[year]) for year in range(max(1, self.cutoff.year - 4), self.cutoff.year + 1)]
        return {
            'cards': [
                card('Completed orders', amount(total.orders), 'By order date', 'primary'),
                card('Total invoiced', amount(total.invoiced, 2), currency, 'amber'),
                card('Amount collected', amount(total.collected if can_collect else None, 2), currency, 'green'),
                card('Collection rate', rate(total.rate if can_collect else None), 'Collected ÷ invoiced', 'blue'),
                card('Outstanding balance', amount(total.outstanding if can_collect else None, 2), currency, 'red'),
            ],
            'charts': [
                chart('quarterly', 'Invoiced vs collected by quarter', 'Up to 12 quarters · grouped by order date',
                      'timeline', trend, wide=True, unit='money',
                      series=[('Invoiced', 'blue'), ('Collected', 'green'), ('Orders', 'amber')] if can_collect
                      else [('Invoiced', 'blue'), ('Orders', 'amber')]),
                chart('warehouses', 'Invoiced by warehouse', 'Top 8 by completed sales value',
                      'bars', invoiced_by_warehouse, unit='money', series=[('', 'primary')]),
                chart('collection', 'Collection rate by warehouse', 'Top 8 by share of invoiced value collected',
                      'bars', warehouse_rates, unit='percent', series=[('', 'green')], available=can_collect),
                chart('order-status', 'Sales order status', 'All orders in the selected period',
                      'donut', status),
                chart('annual', 'Where each year’s sales value stands', f'Five sales years · payments through {formats.date_format(self.cutoff)}',
                      'columns', annual if any(any(row[1:]) for row in annual) else [], unit='money',
                      series=[('Collected', 'green'), ('Balance on part-paid orders', 'red'), ('Unpaid', 'amber')],
                      available=can_collect),
            ],
        }

    def risk(self):
        total = self.total
        can_collect = self.can_collect
        named = sorted(((name, row) for (_, name), row in self.customers.items()),
                       key=lambda entry: (-entry[1].outstanding, -entry[1].invoiced, entry[0]))
        plotted = [row for row in named if row[1].invoiced > ZERO]
        due = [(name, row.outstanding) for name, row in named if row.outstanding > ZERO][:8]
        aging = Decimal(self.age_days) / self.open_count if self.open_count else None
        warehouse_counts = sorted(((name, row.orders) for (_, name), row in self.warehouses.items()),
                                  key=lambda entry: (-entry[1], entry[0]))
        return {
            'cards': [
                card('Total invoiced', amount(total.invoiced, 2), settings.INVENTORY_BASE_CURRENCY, 'primary'),
                card('Outstanding balance', amount(total.outstanding if can_collect else None, 2),
                     settings.INVENTORY_BASE_CURRENCY, 'red'),
                card('Open orders', amount(self.open_count if can_collect else None), 'Orders with a balance', 'amber'),
                card('Average open age', f'{amount(aging, 1)} days' if can_collect and aging is not None else '—',
                     'From order date to cutoff', 'blue'),
                card('Fully unpaid value', amount(self.payment_status['Unpaid'] if can_collect else None, 2),
                     settings.INVENTORY_BASE_CURRENCY, 'red'),
            ],
            'charts': [
                chart('risk-map', 'Customer risk map', 'Invoiced vs outstanding · bubble size shows order count',
                      'scatter', [(name, row.invoiced, row.outstanding, row.orders) for name, row in plotted],
                      wide=True, unit='money', series=[('Above both averages', 'red'), ('Above one average', 'amber'),
                                                       ('At or below both', 'blue')], available=can_collect),
                chart('debtors', 'Largest outstanding balances', 'Top 8 named customers with unpaid balances',
                      'bars', due, unit='money', series=[('', 'red')], available=can_collect),
                chart('methods', 'How orders are paid', 'Posted receipts and gift card redemptions before refunds',
                      'donut', self.payment_methods.most_common(), unit='money', available=can_collect),
                chart('payment-status', 'Invoiced value by payment status', 'Completed orders grouped by settlement',
                      'columns', [(label, self.payment_status[label]) for label in ('Paid', 'Partially paid', 'Unpaid')]
                      if self.payment_status else [], unit='money', series=[('', 'green'), ('', 'amber'), ('', 'red')],
                      available=can_collect),
                chart('order-warehouse', 'Orders by warehouse', 'Share of completed orders',
                      'treemap', warehouse_counts),
            ],
        }

    def league(self, filters):
        can_collect = self.can_collect
        currency = settings.INVENTORY_BASE_CURRENCY
        sort_options = {'outstanding': 'Outstanding balance', 'invoiced': 'Invoiced value', 'orders': 'Order count',
                        'name': 'Customer name'}
        if not can_collect:
            del sort_options['outstanding']
        sort = filters.get('sort')
        if sort not in sort_options:
            sort = next(iter(sort_options))
        customers = []
        totals = Totals()
        largest = max((entry.outstanding for entry in self.customers.values()), default=ZERO)
        for (_, name), entry in self.customers.items():
            customers.append({
                'name': name, 'orders': entry.orders, 'invoiced': entry.invoiced, 'collected': entry.collected,
                'outstanding': entry.outstanding, 'rate': entry.rate,
                'balance_width': round(entry.outstanding / largest * 100, 2) if largest else 0,
            })
            totals.orders += entry.orders
            totals.invoiced += entry.invoiced
            totals.collected += entry.collected
        customers.sort(key=lambda row: (row['name'].casefold(),) if sort == 'name'
                       else (-row[sort], row['name'].casefold()))
        page = Paginator(customers, 15).get_page(filters.get('page'))
        average = totals.invoiced / len(customers) if customers else None
        return {
            'cards': [
                card('Customers served', amount(len(customers)), 'Named customers with completed orders', 'primary'),
                card('Customers with a balance',
                     amount(sum(row['outstanding'] > ZERO for row in customers) if can_collect else None),
                     'Outstanding on completed orders', 'red'),
                card('Customers fully collected',
                     amount(sum(row['rate'] == 100 for row in customers) if can_collect else None),
                     'All invoiced value received', 'amber'),
                card('Average invoice value per customer', amount(average, 2), currency, 'blue'),
                card('Largest customer balance', amount(largest if can_collect else None, 2), currency, 'green'),
            ],
            'league': page, 'league_totals': totals, 'sort': sort, 'sort_options': sort_options,
        }


def dashboard_context(user, filters, today):
    view = filters.get('view')
    if view not in VIEWS:
        view = 'overview'
    access = ReportAccess(user)
    context = {'dashboard_view': view, 'dashboard_views': VIEWS, 'dashboard_title': VIEWS[view],
               'dashboard_currency': settings.INVENTORY_BASE_CURRENCY, 'dashboard_access': access.has(SALES_VIEW)}
    if not context['dashboard_access']:
        return context

    orders = scoped_queryset(SalesOrder.objects.filter(order_date__lte=today), access.scope)
    warehouses = list(scoped_queryset(WareHouse.objects.order_by('name', 'pk'), access.scope, 'pk'))
    earliest = orders.aggregate(first=Min('order_date'))['first']
    years = range(today.year, (earliest or today).year - 1, -1)
    year = filters.get('year', '')
    warehouse = filters.get('warehouse', '')
    warehouse_options = {str(entry.pk) for entry in warehouses}
    context.update({'dashboard_years': years, 'dashboard_year': year,
                    'dashboard_warehouses': warehouses, 'dashboard_warehouse': warehouse})
    if (year and year not in {str(option) for option in years}) or (warehouse and warehouse not in warehouse_options):
        context['dashboard_filter_error'] = 'Choose a year and warehouse available in the dashboard filters.'
        return context
    if warehouse:
        orders = orders.filter(warehouse_id=warehouse)
    year = int(year) if year else None
    cutoff = min(today, date(year, 12, 31)) if year else today
    can_collect = access.has((*SALES_PAYMENT_VIEW, 'accounting.view_accounttransaction'))
    data = SalesDashboard(orders.filter(order_date__lte=cutoff), access.scope, can_collect, cutoff, year, view)
    context.update({'dashboard_cutoff': cutoff, 'dashboard_collections': can_collect})
    if view == 'customers':
        context.update(data.league(filters))
    else:
        context.update(data.overview() if view == 'overview' else data.risk())
    return context
