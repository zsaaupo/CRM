"""Raw material, BOM, and production order validation, options, and execution services."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP, localcontext

from django.conf import settings
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from audit_log.services.services import record_activity
from common.models import ProductStatus
from inventory.models import RAW_MATERIAL_TYPE, Currency, Product, ProductCategory, UnitOfMeasure
from people.models import Party
from warehouse.models import Stock, WareHouse
from warehouse.scope import check_warehouse, lock_warehouse_scope, scoped_queryset, warehouse_scope, warehouse_scope_options
from warehouse.services import MAX_STOCK_QUANTITY, deduct_stock, restock

from ..models import (
    QUANTITY_PRECISION, BillOfMaterials, BOMComponent, ProductionOrder, RawMaterial,
)


def _require_active_warehouse(record, *, allow_existing=True):
    if record.warehouse_id is None:
        return 'Choose an active warehouse.'
    active = WareHouse.objects.filter(pk=record.warehouse_id, is_active=True).exists()
    if active:
        return None
    if allow_existing and record.pk is not None and type(record).objects.filter(
        pk=record.pk, warehouse_id=record.warehouse_id,
    ).exists():
        return None
    return 'Choose an active warehouse.'


def _validate_material_and_unit(material, unit, *, unit_message_template):
    errors = {}
    if material is None or material.product_type_id != RAW_MATERIAL_TYPE:
        errors['raw_material'] = 'Choose a valid raw material item.'
    elif unit is not None and not unit.is_compatible_with(material.unit):
        errors['unit'] = unit_message_template.format(code=material.unit.code)
    return errors


def validate_raw_material(material):
    """Ensure raw materials point to an active warehouse (preserving historical links on edit)."""
    error = _require_active_warehouse(material, allow_existing=True)
    if error:
        raise ModelValidationError({'warehouse': error})


def validate_bom(bom):
    """Normalize BOM text fields and verify the finished product supports in-house production."""
    errors = {}
    for field in ('bom_code', 'name'):
        value = getattr(bom, field)
        if isinstance(value, str):
            setattr(bom, field, value.strip())
            if not value.strip():
                errors[field] = 'This field cannot be blank.'
    if bom.finished_product_id:
        try:
            product = bom.finished_product
        except Product.DoesNotExist:
            product = None
        if product is None:
            errors['finished_product'] = 'Choose an existing finished product.'
        elif product.product_type_id == RAW_MATERIAL_TYPE:
            errors['finished_product'] = 'Raw materials cannot be used as a finished product.'
        elif not product.is_in_house_production:
            errors['finished_product'] = 'Enable in-house production on this product or variant first.'
        elif product.has_variants or product.variants.exists():
            errors['finished_product'] = 'Choose a specific variant or standalone product without child variants.'
    if errors:
        raise ModelValidationError(errors)


def validate_bom_component(component):
    """Validate BOM wastage bounds, raw material type, and unit compatibility."""
    errors = {}
    if component.quantity_basis == BOMComponent.QuantityBasis.GROSS and component.wastage_percent >= Decimal('100'):
        errors['wastage_percent'] = 'Wastage percentage must be below 100% for Gross basis.'
    if component.raw_material_id:
        try:
            material = component.raw_material
        except Product.DoesNotExist:
            material = None
        errors.update(_validate_material_and_unit(
            material, component.unit if component.unit_id else None,
            unit_message_template='Choose {code} or a unit compatible with {code}.',
        ))
    if errors:
        raise ModelValidationError(errors)


def calculate_bom_component_quantity(component, output_qty, *, base_output_qty=None):
    """Return (issued_in_component_unit, issued_in_stock_unit) for output_qty."""
    base = Decimal(base_output_qty if base_output_qty is not None else component.bom.base_output_qty)
    with localcontext() as context:
        context.prec = 50
        scaled = Decimal(component.qty_per_base_output) * Decimal(output_qty) / base
        wastage = Decimal(component.wastage_percent)
        if component.quantity_basis == BOMComponent.QuantityBasis.GROSS:
            total = scaled / (Decimal('1') - wastage / Decimal('100'))
        else:
            total = scaled * (Decimal('1') + wastage / Decimal('100'))
        multiple = Decimal(component.issue_multiple)
        if multiple > 0:
            batches = (total / multiple).to_integral_value(rounding=ROUND_CEILING)
            total = batches * multiple
        issued = total.quantize(QUANTITY_PRECISION, rounding=ROUND_HALF_UP)
    stock_qty = component.unit.convert_to(issued, component.raw_material.unit)
    return issued, stock_qty


def validate_production_order(order):
    """Validate BOM/finished-product match, active BOM, and active warehouse."""
    errors = {}
    if order.bom_id:
        if order.finished_product_id and order.finished_product_id != order.bom.finished_product_id:
            errors['finished_product'] = 'Finished product must match the selected BOM.'
        else:
            order.finished_product_id = order.bom.finished_product_id
        if not order.bom.is_active and (order._state.adding or not ProductionOrder.objects.filter(
            pk=order.pk, bom_id=order.bom_id,
        ).exists()):
            errors['bom'] = 'Choose an active Bill of Materials.'
    if order.warehouse_id:
        warehouse_error = _require_active_warehouse(order, allow_existing=not order._state.adding)
        if warehouse_error:
            errors['warehouse'] = warehouse_error
    if errors:
        raise ModelValidationError(errors)


def validate_production_material_line(line):
    """Validate that the line's raw material is valid and uses a compatible unit."""
    if not line.raw_material_id:
        return
    errors = _validate_material_and_unit(
        line.raw_material, line.unit if line.unit_id else None,
        unit_message_template='Choose {code} or a compatible unit.',
    )
    if errors:
        raise ModelValidationError(errors)


def _option_choices(queryset, *, use_code=False, show_code=False):
    if use_code or show_code:
        rows = queryset.order_by('name', 'pk').values('id', 'name', 'code')
    else:
        rows = queryset.order_by('name', 'pk').values('id', 'name')
    return [
        {
            'value': row['code'] if use_code else row['id'],
            'label': f"{row['name']} ({row['code']})" if show_code and row['code'] else row['name'],
        }
        for row in rows
    ]


def raw_material_form_options(user, scope, *, pk=None):
    """Build dropdown options for creating or editing a raw material."""
    warehouses = WareHouse.objects.filter(is_active=True)
    if pk is None:
        suppliers = Party.objects.filter(is_supplier=True)
    else:
        material = get_object_or_404(scoped_queryset(RawMaterial.objects.select_related('product'), scope), pk=pk)
        warehouses = WareHouse.objects.filter(Q(is_active=True) | Q(pk=material.warehouse_id))
        suppliers = Party.all_objects.filter(Q(is_deleted=False, is_supplier=True) | Q(pk=material.product.supplier_id))
    return {
        'warehouse': _option_choices(scoped_queryset(warehouses, scope, 'pk'), show_code=True),
        'warehouse_scope': warehouse_scope_options(user),
        'status': _option_choices(ProductStatus.objects.all(), use_code=True),
        'category': _option_choices(ProductCategory.objects.all()),
        'unit': _option_choices(UnitOfMeasure.objects.all(), show_code=True),
        'currency': _option_choices(Currency.objects.all(), use_code=True, show_code=True),
        'supplier': _option_choices(suppliers, show_code=True),
        'base_currency': settings.INVENTORY_BASE_CURRENCY,
    }


def eligible_finished_products():
    return Product.objects.regular_products().transaction_products().filter(
        is_in_house_production=True, variants__isnull=True,
    ).select_related('unit').order_by('name', 'pk')


def raw_material_catalog_options():
    materials = list(
        Product.objects.filter(product_type_id=RAW_MATERIAL_TYPE)
        .select_related('unit', 'unit__base_unit')
        .order_by('name', 'pk')
    )
    units = list(UnitOfMeasure.objects.filter(is_active=True).select_related('base_unit').order_by('name', 'pk'))
    result = []
    for material in materials:
        compatible = [
            {'value': unit.pk, 'label': f'{unit.name} ({unit.code})', 'code': unit.code,
             'factor': str(unit.conversion_factor), 'root_id': unit.root_unit_id}
            for unit in units if unit.is_compatible_with(material.unit)
        ]
        result.append({
            'value': material.pk,
            'label': f'{material.sku} — {material.name}',
            'sku': material.sku,
            'name': material.name,
            'unit': material.unit_id,
            'unit_label': f'{material.unit.name} ({material.unit.code})',
            'unit_code': material.unit.code,
            'compatible_units': compatible,
        })
    return result


def bom_form_options():
    """Build dropdown options for BOM creation and editing."""
    return {
        'finished_product': [
            {
                'value': row.pk,
                'label': f'{row.sku} — {row.name}',
                'unit_code': row.unit.code,
            }
            for row in eligible_finished_products()
        ],
        'raw_material': raw_material_catalog_options(),
        'quantity_basis': [
            {'value': value, 'label': label}
            for value, label in BOMComponent.QuantityBasis.choices
        ],
    }


def preview_bom_requirements(user, bom, output_qty, *, warehouse_id=None):
    """Validate warehouse scope when supplied and compute BOM requirements."""
    if warehouse_id is not None:
        check_warehouse(warehouse_scope(user), warehouse_id)
    return calculate_bom_requirements(bom, output_qty, warehouse_id=warehouse_id)


def production_order_form_options(user, scope):
    """Build dropdown options and warehouse stock map for production order forms."""
    warehouses = list(scoped_queryset(WareHouse.objects.filter(is_active=True), scope, 'pk').order_by('name', 'pk'))
    boms = list(
        BillOfMaterials.objects.filter(is_active=True)
        .select_related('finished_product', 'finished_product__unit')
        .prefetch_related('components__raw_material__unit', 'components__unit')
        .order_by('name', 'pk')
    )
    stock_rows = list(
        Stock.objects.filter(warehouse_id__in=[wh.pk for wh in warehouses])
        .values('warehouse_id', 'product_id', 'quantity')
    )
    stock_map = {f'{row["warehouse_id"]}:{row["product_id"]}': str(row['quantity']) for row in stock_rows}
    return {
        'warehouse_scope': warehouse_scope_options(user),
        'warehouse': [{'value': wh.pk, 'label': str(wh)} for wh in warehouses],
        'bom': [
            {
                'value': bom.pk,
                'label': f'{bom.bom_code} — {bom.name} ({bom.finished_product.sku} · {bom.finished_product.name})',
                'finished_product': bom.finished_product_id,
                'finished_product_label': f'{bom.finished_product.sku} — {bom.finished_product.name}',
                'finished_product_unit': bom.finished_product.unit.code,
                'base_output_qty': str(bom.base_output_qty),
            }
            for bom in boms
        ],
        'raw_material': raw_material_catalog_options(),
        'stock_map': stock_map,
    }


def lock_raw_material(pk, actor):
    """Call inside atomic before changing or deleting a material."""
    scope = lock_warehouse_scope(actor)
    records = scoped_queryset(RawMaterial.objects.order_by().select_for_update(), scope)
    try:
        return records.get(pk=pk)
    except RawMaterial.DoesNotExist as exc:
        raise NotFound('Raw material not found.') from exc


class ProductionCompleted(APIException):
    status_code = 409
    default_detail = 'Completed production orders and their material lines are read-only and cannot be changed or deleted.'
    default_code = 'production_completed'


class ProductionBusy(APIException):
    status_code = 409
    default_detail = (
        'This production order or stock is being updated. Retry the request; '
        'completing the same production order does not update stock twice.'
    )
    default_code = 'production_busy'


def require_production_line_permission(request, action):
    if request is not None and not has_role_permissions(request.user, (f'raw_material.{action}_productionmaterialline',)):
        raise PermissionDenied(f'You do not have permission to {action} production material lines.')


def require_bom_component_permission(request, action):
    if request is not None and not has_role_permissions(request.user, (f'raw_material.{action}_bomcomponent',)):
        raise PermissionDenied(f'You do not have permission to {action} BOM components.')


def calculate_bom_requirements(bom, output_qty, *, warehouse_id=None):
    """Calculate component quantities and optional warehouse stock availability for output_qty."""
    components = list(bom.components.select_related('raw_material__unit', 'unit').order_by('line_number', 'pk'))
    stock_by_product = {}
    if warehouse_id is not None and components:
        stock_by_product = {
            row['product_id']: row['quantity']
            for row in Stock.objects.filter(
                warehouse_id=warehouse_id,
                product_id__in=[component.raw_material_id for component in components],
            ).values('product_id', 'quantity')
        }
    requirements = []
    all_sufficient = True
    for component in components:
        issued_qty, stock_qty = component.required_quantity(output_qty, base_output_qty=bom.base_output_qty)
        entry = {
            'line_number': component.line_number,
            'raw_material': component.raw_material_id,
            'raw_material_sku': component.raw_material.sku,
            'raw_material_name': component.raw_material.name,
            'unit': component.unit_id,
            'unit_code': component.unit.code,
            'planned_qty': str(issued_qty),
            'stock_unit_id': component.raw_material.unit_id,
            'stock_unit_code': component.raw_material.unit.code,
            'required_stock_qty': str(stock_qty),
        }
        if warehouse_id is not None:
            available = stock_by_product.get(component.raw_material_id, Decimal('0'))
            shortage = max(Decimal('0'), stock_qty - available)
            purchase_qty = min(shortage.to_integral_value(rounding=ROUND_CEILING), MAX_STOCK_QUANTITY - available)
            sufficient = available >= stock_qty
            if not sufficient:
                all_sufficient = False
            entry.update({
                'available_stock_qty': str(available),
                'shortage_qty': str(shortage),
                'suggested_purchase_qty': str(purchase_qty),
                'is_sufficient': sufficient,
            })
        requirements.append(entry)
    return {'requirements': requirements, 'all_sufficient': all_sufficient if warehouse_id is not None else None}


def production_material_availability(order):
    """Compare planned material lines against current warehouse Stock without mutating balances."""
    lines = list(order.items.select_related('raw_material__unit', 'unit').order_by('line_number', 'pk'))
    stock_by_product = {
        row['product_id']: row['quantity']
        for row in Stock.objects.filter(
            warehouse_id=order.warehouse_id,
            product_id__in=[line.raw_material_id for line in lines],
        ).values('product_id', 'quantity')
    } if order.warehouse_id and lines else {}
    entries = []
    all_sufficient = True
    for line in lines:
        qty = line.actual_qty if (order.is_completed and line.actual_qty is not None) else line.planned_qty
        stock_qty = line.unit.convert_to(qty, line.raw_material.unit)
        available = stock_by_product.get(line.raw_material_id, Decimal('0'))
        shortage = max(Decimal('0'), stock_qty - available)
        sufficient = available >= stock_qty
        if not sufficient:
            all_sufficient = False
        entries.append({
            'id': line.pk,
            'line_number': line.line_number,
            'raw_material': line.raw_material_id,
            'raw_material_sku': line.raw_material.sku,
            'raw_material_name': line.raw_material.name,
            'unit': line.unit_id,
            'unit_code': line.unit.code,
            'planned_qty': str(line.planned_qty),
            'actual_qty': str(line.actual_qty) if line.actual_qty is not None else None,
            'stock_unit_code': line.raw_material.unit.code,
            'required_stock_qty': str(stock_qty),
            'available_stock_qty': str(available),
            'shortage_qty': str(shortage),
            'is_sufficient': sufficient,
        })
    return {'all_sufficient': all_sufficient, 'lines': entries}


def lock_production_order(pk, actor):
    """Call inside atomic. Serialize production edits with completion, including on SQLite."""
    try:
        scope = lock_warehouse_scope(actor)
        orders = scoped_queryset(ProductionOrder.objects.all(), scope)
        orders.filter(pk=pk, is_completed=False).update(is_completed=False)
        order = orders.select_for_update().get(pk=pk)
    except ProductionOrder.DoesNotExist as exc:
        raise NotFound('Production order not found.') from exc
    if order.is_completed:
        raise ProductionCompleted()
    return order


@transaction.atomic
def delete_production_order(order, request):
    order = lock_production_order(order.pk, request.user)
    if not has_role_permissions(request.user, ('raw_material.delete_productionorder',)):
        raise PermissionDenied('Your role does not have permission to delete production orders.')
    if order.items.exists():
        require_production_line_permission(request, 'delete')
        order.items.all().delete()
    order.delete()


@transaction.atomic
def delete_bom(bom, request):
    if not has_role_permissions(request.user, ('raw_material.delete_billofmaterials',)):
        raise PermissionDenied('Your role does not have permission to delete Bills of Materials.')
    if bom.components.exists():
        require_bom_component_permission(request, 'delete')
    bom.delete()


def complete_production(actor, production_order_id, *, actual_good_qty=None, materials=None):
    if not has_role_permissions(actor, ('raw_material.change_productionorder',)):
        raise PermissionDenied('Your role does not have permission to complete a production order.')
    try:
        with transaction.atomic(), localcontext() as context:
            context.prec = 50
            scope = lock_warehouse_scope(actor)
            if not has_role_permissions(actor, ('raw_material.change_productionorder',)):
                raise PermissionDenied('Your role does not have permission to complete a production order.')
            orders = scoped_queryset(ProductionOrder.objects.all(), scope)
            now = timezone.now()
            claimed = orders.filter(pk=production_order_id, is_completed=False).update(
                is_completed=True, completed_at=now, modified_by=actor.get_username(), updated_at=now,
            )
            try:
                order = orders.select_for_update().get(pk=production_order_id)
            except ProductionOrder.DoesNotExist as exc:
                raise NotFound('Production order not found.') from exc
            if not claimed:
                return order, False
            if not order.warehouse_id:
                raise ValidationError({'warehouse': 'Set the warehouse on this production order before completing it.'})
            warehouse = WareHouse.objects.select_for_update().filter(pk=order.warehouse_id).first()
            if warehouse is None or not warehouse.is_active:
                raise ValidationError({'warehouse': 'Choose an active warehouse.'})

            good_qty = Decimal(actual_good_qty) if actual_good_qty is not None else order.planned_qty
            if good_qty <= 0:
                raise ValidationError({'actual_good_qty': 'Produced good quantity must be greater than zero.'})

            lines = list(order.items.select_related('raw_material__unit', 'unit').order_by('line_number', 'pk'))
            if not lines:
                raise ValidationError({'items': 'Add at least one raw material line before completing.'})

            overrides = {}
            if materials is not None:
                by_id = {line.pk: line for line in lines}
                by_material = {line.raw_material_id: line for line in lines}
                for idx, entry in enumerate(materials):
                    line = None
                    if entry.get('id') is not None:
                        line = by_id.get(entry['id'])
                    elif entry.get('raw_material') is not None:
                        line = by_material.get(entry['raw_material'])
                    if line is None:
                        raise ValidationError({'materials': f'Material entry {idx + 1} does not match this production order.'})
                    if line.pk in overrides:
                        raise ValidationError({'materials': 'Duplicate raw material entry in completion payload.'})
                    qty = Decimal(entry['actual_qty'])
                    if qty < 0:
                        raise ValidationError({'materials': 'Actual consumed quantity cannot be negative.'})
                    overrides[line.pk] = qty

            product_ids = {line.raw_material_id for line in lines} | {order.finished_product_id}
            products = {
                product.pk: product
                for product in Product.objects.select_for_update().filter(pk__in=product_ids).order_by('pk')
            }
            if order.finished_product_id not in products:
                raise ValidationError({'finished_product': 'Finished product does not exist.'})

            raw_quantities = defaultdict(Decimal)
            username = actor.get_username()
            for line in lines:
                product = products.get(line.raw_material_id)
                if product is None:
                    raise ValidationError({'items': f'Line {line.line_number}: raw material not found.'})
                actual_qty = overrides.get(line.pk, line.actual_qty if line.actual_qty is not None else line.planned_qty)
                if actual_qty < 0:
                    raise ValidationError({'items': f'Line {line.line_number}: actual quantity cannot be negative.'})
                stock_qty = line.unit.convert_to(actual_qty, product.unit)
                if actual_qty > 0 and stock_qty == 0:
                    raise ValidationError({
                        'materials': f'Line {line.line_number}: enter zero or a quantity of at least 0.01 in the stock unit after conversion.',
                    })
                if stock_qty > 0:
                    raw_quantities[line.raw_material_id] += stock_qty
                line.actual_qty = actual_qty
                line.modified_by = username
                line.save(update_fields=['actual_qty', 'modified_by', 'updated_at'])

            if raw_quantities:
                deduct_stock(warehouse, raw_quantities, products, actor, now)
            restock(warehouse, {order.finished_product_id: good_qty}, actor, now)

            order.actual_good_qty = good_qty
            order.save(update_fields=['actual_good_qty'])
            record_activity(order, 'completed', actor=actor)
            return order, True
    except OperationalError as exc:
        if 'locked' in str(exc).lower() or 'deadlock' in str(exc).lower():
            raise ProductionBusy() from exc
        raise
    except IntegrityError as exc:
        raise ProductionBusy('The production order could not be completed. Check stock references and retry.') from exc
    except InvalidOperation as exc:
        raise ValidationError({'quantity': 'The stock quantity exceeds database precision. Production was not completed.'}) from exc
