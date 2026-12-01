"""Public sale domain services."""

from django.utils import timezone

from ..permissions import (
    ACTION_PERMISSIONS, ITEM_VIEW, POS_PERMS, QUOTE_ADD, QUOTE_DELETE, QUOTE_DETAIL, QUOTE_EDIT, QUOTE_VIEW,
    RETURN_CREATE, RETURN_EDIT, RETURN_VIEW, RETURN_WRITE, SOURCE_PERMISSIONS,
)
from .delivery import (
    DeliveryConflict, REASSIGNABLE_STATUSES, STATUS_TRANSITIONS, active_courier, adjust_delivery_stock, assign_delivery,
    transition_delivery, update_delivery,
)
from .instruments import (
    CARD_COLUMNS, CENT, COUPON_COLUMNS, Kind, MAX_VALUE, card_data, consume_coupon, coupon_data, coupon_discount,
    deactivate_instruments, export_instruments_table, has_instrument_permission, insert_coded, issue_card,
    list_instruments, manage_gift_card_action, move_card, record_entry, render_gift_card_image,
    require_instrument_permission, validate_card,
)
from .pos import (
    cancel_pos_ticket, digest, get_pos_ticket, money, portable, pos_catalog, pos_customers, pos_history,
    pos_quote, price, price_cart, products, save_ticket, settle_tenders, ticket_info, warehouse_for,
)
from .returns import (
    ReturnBusy, ReturnCompleted, check_stored_return_quantities, complete_return, completed_orders,
    create_sales_return, delete_sales_return, lock_return, require_return_permissions, returned_quantities,
    sales_return_options, scoped_returns, update_sales_return, validate_items,
)
from .services import (
    CHALAN_PRICE_FIELDS, ChalanDelivered, ChalanStockInTransit, QuotationBusy, QuotationConflict, SaleBusy,
    SaleCompleted, Status, apply_quotation_action, available_actions, chalan_form_options, complete_sale, create_quotation,
    delete_chalan, delete_order, delete_quotation, eligible_lines, generate_packing_slip, is_lock_or_deadlock,
    line_values, lock_chalan, lock_order, lock_quotation, replace_sales_lines, require_draft, require_editable_chalan,
    require_item_permission, require_permissions, sale_csv_template, sales_currency_options, sales_form_options,
    sales_product_options, sales_values, save_chalan_items, update_quotation, validate_dispatched_stock,
)

__all__ = [
    'ACTION_PERMISSIONS', 'CARD_COLUMNS', 'CENT', 'CHALAN_PRICE_FIELDS', 'COUPON_COLUMNS', 'ChalanDelivered',
    'ChalanStockInTransit', 'DeliveryConflict', 'ITEM_VIEW', 'Kind', 'MAX_VALUE', 'POS_PERMS', 'QUOTE_ADD',
    'QUOTE_DELETE', 'QUOTE_DETAIL', 'QUOTE_EDIT', 'QUOTE_VIEW', 'QuotationBusy', 'QuotationConflict',
    'REASSIGNABLE_STATUSES', 'RETURN_CREATE', 'RETURN_EDIT', 'RETURN_VIEW', 'RETURN_WRITE', 'ReturnBusy',
    'ReturnCompleted', 'SOURCE_PERMISSIONS', 'STATUS_TRANSITIONS', 'SaleBusy', 'SaleCompleted', 'Status',
    'active_courier', 'adjust_delivery_stock', 'apply_quotation_action', 'assign_delivery', 'available_actions',
    'cancel_pos_ticket', 'card_data', 'chalan_form_options', 'check_stored_return_quantities', 'complete_return',
    'complete_sale', 'completed_orders', 'consume_coupon', 'coupon_data', 'coupon_discount', 'create_quotation',
    'create_sales_return', 'deactivate_instruments', 'delete_chalan', 'delete_order', 'delete_quotation',
    'delete_sales_return', 'digest', 'eligible_lines', 'export_instruments_table', 'generate_packing_slip',
    'get_pos_ticket', 'has_instrument_permission', 'insert_coded', 'is_lock_or_deadlock', 'issue_card', 'line_values',
    'list_instruments', 'lock_chalan', 'lock_order', 'lock_quotation', 'lock_return', 'manage_gift_card_action',
    'money', 'move_card', 'portable', 'pos_catalog', 'pos_customers', 'pos_history', 'pos_quote', 'price',
    'price_cart', 'products', 'record_entry', 'render_gift_card_image', 'replace_sales_lines', 'require_draft',
    'require_editable_chalan', 'require_instrument_permission', 'require_item_permission', 'require_permissions',
    'require_return_permissions', 'returned_quantities', 'sale_csv_template', 'sales_currency_options',
    'sales_form_options', 'sales_product_options', 'sales_return_options', 'sales_values', 'save_chalan_items',
    'save_ticket', 'scoped_returns', 'settle_tenders', 'ticket_info', 'timezone', 'transition_delivery',
    'update_delivery', 'update_quotation', 'update_sales_return', 'validate_card', 'validate_dispatched_stock',
    'validate_items', 'warehouse_for',
]
