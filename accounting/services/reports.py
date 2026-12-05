"""Build accounting reports from posted transactions."""

from collections import defaultdict
from itertools import groupby

from django.conf import settings
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, CharField, Q, Value, When
from django.db.models.functions import Cast, Concat

from warehouse.scope import all_warehouse_access, scoped_queryset

from ..models import AccountTransaction, FinancialAccount, ZERO


# Balance sheet

AMOUNTS = ('opening_balance', 'inflow', 'outflow', 'balance')


def _balance_sheet_totals(rows):
    return {field: sum((row[field] for row in rows), ZERO) for field in AMOUNTS}


@transaction.atomic
def balance_sheet(scope, filters):
    accounts = scoped_queryset(FinancialAccount.objects.filter(
        is_active=True, currency=settings.INVENTORY_BASE_CURRENCY), scope)
    if filters['search']:
        accounts = accounts.filter(name__icontains=filters['search'])
    rows = {}
    for account in accounts.order_by('pk'):
        rows[account.pk] = dict(id=account.pk, name=account.name, type=account.get_type_display(),
                                opening_balance=account.opening_balance, inflow=ZERO, outflow=ZERO)
    postings = AccountTransaction.objects.filter(account__in=accounts).order_by()
    for pk, direction, amount in postings.values_list('account_id', 'direction', 'amount').iterator():
        rows[pk][direction] += amount
    for row in rows.values():
        row['balance'] = row['opening_balance'] + row['inflow'] - row['outflow']

    def sort_value(row):
        value = row[filters['sort_by']]
        return value.casefold() if isinstance(value, str) else value

    ordered = sorted(rows.values(), key=sort_value, reverse=filters['sort_dir'] == 'desc')
    limit = filters['limit']
    pager = Paginator(ordered, max(len(ordered), 1) if limit == 'all' else int(limit))
    page = pager.get_page(filters['page'])
    return dict(results=page.object_list, page_totals=_balance_sheet_totals(page.object_list),
                filtered_totals=_balance_sheet_totals(ordered),
                page=page.number, pages=pager.num_pages, count=pager.count, start=page.start_index(),
                end=page.end_index(), page_numbers=list(pager.get_elided_page_range(page.number, on_each_side=1)),
                currency=settings.INVENTORY_BASE_CURRENCY,
                scope_label='All warehouses and shared accounts' if all_warehouse_access(scope) else str(scope.warehouse))


# Daybook

SOURCES = {
    'fund_transfer': ('Fund transfer', Q(transfer__transfer_type='fund_transfer')),
    'money_transfer': ('Money transfer', Q(transfer__transfer_type='money_transfer')),
    'sale': ('Sales payment', Q(sales_payment__isnull=False, sales_payment__sales_return__isnull=True)),
    'chalan': ('Chalan payment', Q(chalan_payment__isnull=False)),
    'sales_refund': ('Sales refund', Q(sales_payment__sales_return__isnull=False)),
    'purchase': ('Purchase payment', Q(purchase_payment__isnull=False, purchase_payment__purchase_return__isnull=True)),
    'purchase_refund': ('Purchase refund', Q(purchase_payment__purchase_return__isnull=False)),
    'expense': ('Expense payment', Q(expense_payment__isnull=False)),
    'income': ('Income payment', Q(income_payment__isnull=False)),
    'tax_deposit': ('Government tax deposit', Q(tax_deposit__isnull=False)),
}
VOUCHERS = {'transfer': 'TR', 'expense_payment': 'EP', 'income_payment': 'IP', 'sales_payment': 'SP',
            'purchase_payment': 'PP', 'chalan_payment': 'CP', 'tax_deposit': 'TX'}


def daybook(accounts, filters, page, printing):
    rows = AccountTransaction.objects.filter(account__in=accounts).select_related(
        'account', *VOUCHERS, 'income_payment__income__category', 'expense_payment__expense__category')
    if filters.get('start_date'):
        rows = rows.filter(date__gte=filters['start_date'])
    if filters.get('end_date'):
        rows = rows.filter(date__lte=filters['end_date'])
    if filters['account']:
        rows = rows.filter(account=filters['account'])
    if filters['source']:
        rows = rows.filter(SOURCES[filters['source']][1])
    # Use the actual document numbers so filtering, ordering and grouping agree.
    voucher = Case(*[
        When(**{f'{field}__isnull': False}, then=Concat(Value(prefix + '-'), Cast(f'{field}_id', CharField())))
        for field, prefix in VOUCHERS.items()
    ], output_field=CharField())
    rows = rows.annotate(voucher=voucher)
    if filters['q']:
        term = filters['q']
        match = Q(account__name__icontains=term) | Q(voucher__icontains=term)
        for field in VOUCHERS:
            match |= Q(**{f'{field}__reference__icontains': term})
        match |= Q(income_payment__income__category__name__icontains=term)
        match |= Q(expense_payment__expense__category__name__icontains=term)
        for label, predicate in SOURCES.values():
            if term.casefold() in label.casefold():
                match |= predicate
        rows = rows.filter(match)
    order = '-' if filters['order'] == 'newest' else ''
    rows = rows.order_by(order + 'date', order + 'voucher', 'pk')
    groups = rows.values_list('date', 'voucher').order_by(order + 'date', order + 'voucher').distinct()
    pager = Paginator(groups, 25)
    selected = pager.get_page(page)
    if not printing:
        match = Q(pk__in=[])
        for date, number in selected:
            match |= Q(date=date, voucher=number)
        visible = rows.filter(match)
    else:
        visible = rows
    totals = defaultdict(lambda: ZERO)
    for direction, amount in rows.order_by().values_list('direction', 'amount').iterator():
        totals[direction] += amount
    entries = []
    for (date, number), lines in groupby(visible.iterator(), key=lambda r: (r.date, r.voucher)):
        lines = list(lines)
        first = lines[0]
        source = next(getattr(first, field) for field in VOUCHERS if getattr(first, field + '_id'))
        if first.transfer_id:
            label = source.get_transfer_type_display()
            narration = label
        elif first.income_payment_id:
            label = 'Income payment'
            narration = source.income.category.name
        elif first.expense_payment_id:
            label = 'Expense payment'
            narration = source.expense.category.name
        else:
            label = source.type_label
            narration = label
        entry = dict(date=date, voucher=number, source=label, reference=source.reference, narration=narration,
                     created_by=source.create_by, lines=[], inflow=ZERO, outflow=ZERO)
        for line in lines:
            entry[line.direction] += line.amount
            entry['lines'].append(dict(account=line.account_id, name=line.account.name, posted_by=line.create_by,
                                       posted_at=line.created_at, direction=line.direction, amount=line.amount))
        entries.append(entry)
    return dict(entries=entries, inflow=totals['inflow'], outflow=totals['outflow'],
                net=totals['inflow'] - totals['outflow'], page=selected.number,
                pages=pager.num_pages, count=pager.count, start=filters.get('start_date'), end=filters.get('end_date'))
