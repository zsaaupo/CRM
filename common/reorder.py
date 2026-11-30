from decimal import Decimal

from django.db.models import CharField, Exists, F, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce


def is_low_stock(quantity, reorder_level):
    return reorder_level is not None and quantity <= reorder_level


def stock_subquery():
    from warehouse.models import Stock

    return Stock.objects.filter(
        product_id=OuterRef('product_id'), warehouse_id=OuterRef('warehouse_id'),
    )


def with_on_hand(queryset):
    quantity = stock_subquery().values('quantity')[:1]
    return queryset.annotate(on_hand=Coalesce(Subquery(quantity), Value(Decimal('0'))))


def alert_rows(queryset, item_type, *, require_stock=False):
    if require_stock:
        queryset = queryset.filter(Exists(stock_subquery()))
    return with_on_hand(queryset).filter(
        warehouse__is_active=True, reorder_level__isnull=False, on_hand__lte=F('reorder_level'),
    ).order_by().values(
        'product_id', 'warehouse_id', 'reorder_level', 'on_hand',
        item_type=Value(item_type, output_field=CharField()),
        name=F('product__name'),
        sku=F('product__sku'),
        warehouse_name=F('warehouse__name'),
        unit_code=F('product__unit__code'),
    )
