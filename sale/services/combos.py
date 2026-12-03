from collections import defaultdict
from decimal import Decimal

from django.db.models import Exists, F, OuterRef, Q
from rest_framework.exceptions import ValidationError

from inventory.models import ProductComponent
from inventory.services.combos import component_products
from warehouse.models import Stock


def available_catalog(rows, warehouse):
    stocked = Stock.objects.filter(warehouse=warehouse, product_id=OuterRef('pk'), quantity__gt=0)
    recipes = ProductComponent.objects.filter(combo_id=OuterRef('pk'))
    component_stock = Stock.objects.filter(
        warehouse=warehouse, product_id=OuterRef('product_id'), quantity__gte=OuterRef('quantity'),
    )
    missing = recipes.filter(
        ~Exists(component_stock) | ~Q(product_id__in=component_products().values('pk')) | ~Q(unit_id=F('product__unit_id')),
    )
    return rows.filter(
        (Q(product_type__uses_components=False) & Exists(stocked))
        | (Q(product_type__uses_components=True, product_type__is_active=True) & Exists(recipes) & ~Exists(missing)),
    )


def catalog_combo_counts(products, warehouse):
    recipes = ProductComponent.objects.filter(combo_id__in=[
        product.pk for product in products if product.product_type.uses_components
    ])
    stock = dict(Stock.objects.filter(warehouse=warehouse, product_id__in=recipes.values('product_id'))
                 .values_list('product_id', 'quantity'))
    counts = {}
    for part in recipes:
        available = int(stock.get(part.product_id, Decimal(0)) // part.quantity)
        counts[part.combo_id] = min(counts.get(part.combo_id, available), available)
    return counts


def priced_recipes(products):
    combos = [product for product in products if product.product_type.uses_components]
    ids = {product.pk for product in combos}
    if not ids:
        return {}
    if any(not product.product_type.is_active for product in combos):
        raise ValidationError({'items': 'A combo product type is inactive.'})
    parts = list(ProductComponent.objects.filter(combo_id__in=ids).select_related('product', 'unit'))
    eligible = set(component_products().filter(pk__in={part.product_id for part in parts}).values_list('pk', flat=True))
    recipes = defaultdict(list)
    for part in parts:
        if part.product_id not in eligible or part.unit_id != part.product.unit_id:
            raise ValidationError({'items': f'Combo component {part.product.sku} is unavailable or its unit has changed.'})
        recipes[part.combo_id].append({
            'product': part.product_id, 'name': part.product.name, 'sku': part.product.sku,
            'unit': part.unit_id, 'unit_code': part.unit.code, 'quantity': part.quantity,
        })
    if ids - recipes.keys():
        raise ValidationError({'items': 'Each combo needs at least one component.'})
    return recipes


def check_cart_stock(warehouse, items):
    quantities = defaultdict(Decimal)
    labels = {}
    for item in items:
        quantity = Decimal(item['quantity'])
        if parts := item.get('components'):
            for part in parts:
                quantities[part['product']] += quantity.to_integral_value() * Decimal(part['quantity'])
                labels[part['product']] = part['sku']
        else:
            quantities[item['product']] += quantity
            labels[item['product']] = item['sku']
    stock = dict(Stock.objects.filter(warehouse=warehouse, product_id__in=quantities).values_list('product_id', 'quantity'))
    for product_id, quantity in quantities.items():
        if stock.get(product_id, 0) < quantity:
            raise ValidationError({'items': f'Insufficient stock for {labels[product_id]} in {warehouse.name}.'})


def sold_stock(line, quantity, products):
    parts = list(line.combo_components.all())
    if parts:
        if quantity != quantity.to_integral_value():
            raise ValidationError({'items': 'Enter a whole number of combos.'})
        for part in parts:
            if part.unit_id != products[part.product_id].unit_id:
                raise ValidationError({'items': f'The stock unit for {products[part.product_id].sku} has changed.'})
            yield part.product_id, part.quantity * quantity.to_integral_value()
    else:
        if products[line.product_id].product_type.uses_components:
            raise ValidationError({'items': 'Sell this combo through POS to record its components.'})
        yield line.product_id, quantity
