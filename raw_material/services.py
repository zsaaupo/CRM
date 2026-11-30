from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from audit_log.services.services import record_activity
from inventory.models import Product
from warehouse.models import Stock, WareHouse
from warehouse.scope import lock_warehouse_scope, scoped_queryset
from warehouse.services import deduct_stock, restock

from .models import ProductionOrder, RawMaterial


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
            sufficient = available >= stock_qty
            if not sufficient:
                all_sufficient = False
            entry.update({
                'available_stock_qty': str(available),
                'shortage_qty': str(shortage),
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
