from django.conf import settings
from rest_framework.exceptions import ValidationError

from inventory.models import Product, ProductComponent


def component_products():
    return (
        Product.objects.stock_products().regular_products().transaction_products()
        .exclude(product_type_id__in=('service', 'digital'))
        .filter(status_id='active', status__is_active=True, product_type__is_active=True, unit__is_active=True,
                currency_id=settings.INVENTORY_BASE_CURRENCY, currency__is_active=True)
    )


def component_options(product=None, *, include_cost=False):
    products = component_products()
    if product:
        products = products.exclude(pk=product.pk)
    return [
        {'value': row.pk, 'label': f'{row.sku} — {row.name}', 'unit': row.unit.code,
         **({'cost': str(row.cost_price)} if include_cost else {})}
        for row in products.select_related('unit').order_by('name', 'pk')
    ]


def validate_components(items, combo=None):
    if not items:
        raise ValidationError({'combo_components': 'Add at least one component.'})
    ids = {item['product'] for item in items}
    if len(ids) != len(items):
        raise ValidationError({'combo_components': 'Add each component once and set its quantity.'})
    if combo and combo.pk in ids:
        raise ValidationError({'combo_components': 'A combo cannot contain itself.'})
    products = component_products().filter(pk__in=ids).in_bulk()
    if len(products) != len(ids):
        raise ValidationError({'combo_components': 'Choose active, stock-managed products in the base currency.'})
    return products


def replace_components(combo, items):
    products = validate_components(items, combo)
    combo.components.all().delete()
    ProductComponent.objects.bulk_create([
        ProductComponent(combo=combo, product_id=item['product'], unit_id=products[item['product']].unit_id,
                         quantity=item['quantity'])
        for item in items
    ])
