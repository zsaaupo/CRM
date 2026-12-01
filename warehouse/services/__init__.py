"""Public warehouse domain services."""

from ..models import Stock
from .access import (
    WarehouseAccessBusy, assignment_manager_scope, check_assignment_scope, check_user_role_assignment,
    lock_assignment_write, managed_assignments, role_warehouse_access_options,
)
from .activity import ACTIVITY_REPORT_SPECS, activity_report_filter, available_reports
from .adjustments import (
    AdjustmentBusy, AdjustmentCompleted, adjustment_changes, adjustment_form_options, apply_stock_change,
    complete_adjustment, delete_stock_adjustment, lock_editable_adjustment, save_adjustment_items,
    saved_adjustment_record,
)
from .services import (
    MAX_STOCK_QUANTITY, MAX_TRANSFER_CSV_BYTES, MAX_TRANSFER_CSV_ERRORS, MAX_TRANSFER_CSV_ROWS,
    TRANSFER_CSV_HEADERS, TransferBusy, TransferCompleted, check_transfer_warehouses, complete_transfer,
    create_warehouse_transfer, deduct_stock, delete_warehouse_transfer, lock_transfer, parse_transfer_csv_items,
    parse_transfer_rows, replace_transfer_lines, require_transfer_permission, restock, stock_chart_summary,
    transfer_csv_template, transfer_form_options, transfer_queryset, update_warehouse_transfer,
)
from .stock_count_files import (
    COUNT_HEADERS, CountEntry, MAX_COUNT_FILE, count_sheet, csv_sku, csv_text, decimal_text, export_stock_counts,
    parse_count_file, xlsx_response,
)
from .stock_counts import (
    ADD_COUNT, COUNT_ORDERING, CountConflict, DRAFT_COUNT_ADJUSTMENT, FINALIZE_COUNT, VIEW_COUNT, authorize,
    count_options, count_page, count_records, create_finalized_count_adjustment, create_stock_count,
    create_variance_adjustment, finalize_stock_count, lock_count_warehouse, match_counts, movement_check,
    normalize_sku, require_current_stock, save_header, stock_count_detail_payload, stock_count_options_payload,
    summarize_count, validate_count_adjustment, with_stock_event,
)

__all__ = [
    'ACTIVITY_REPORT_SPECS', 'ADD_COUNT', 'AdjustmentBusy', 'AdjustmentCompleted', 'COUNT_HEADERS', 'COUNT_ORDERING',
    'CountConflict', 'CountEntry', 'DRAFT_COUNT_ADJUSTMENT', 'FINALIZE_COUNT', 'MAX_COUNT_FILE', 'MAX_STOCK_QUANTITY',
    'MAX_TRANSFER_CSV_BYTES', 'MAX_TRANSFER_CSV_ERRORS', 'MAX_TRANSFER_CSV_ROWS', 'Stock', 'TRANSFER_CSV_HEADERS',
    'TransferBusy', 'TransferCompleted', 'VIEW_COUNT', 'WarehouseAccessBusy', 'activity_report_filter',
    'adjustment_changes', 'adjustment_form_options', 'apply_stock_change', 'assignment_manager_scope', 'authorize',
    'available_reports', 'check_assignment_scope', 'check_transfer_warehouses', 'check_user_role_assignment',
    'complete_adjustment', 'complete_transfer', 'count_options', 'count_page', 'count_records', 'count_sheet',
    'create_finalized_count_adjustment', 'create_stock_count', 'create_variance_adjustment',
    'create_warehouse_transfer', 'csv_sku', 'csv_text', 'decimal_text', 'deduct_stock', 'delete_stock_adjustment',
    'delete_warehouse_transfer', 'export_stock_counts', 'finalize_stock_count', 'lock_assignment_write',
    'lock_count_warehouse', 'lock_editable_adjustment', 'lock_transfer', 'managed_assignments', 'match_counts',
    'movement_check', 'normalize_sku', 'parse_count_file', 'parse_transfer_csv_items', 'parse_transfer_rows',
    'replace_transfer_lines', 'require_current_stock', 'require_transfer_permission', 'restock',
    'role_warehouse_access_options', 'save_adjustment_items', 'save_header', 'saved_adjustment_record',
    'stock_chart_summary', 'stock_count_detail_payload', 'stock_count_options_payload', 'summarize_count',
    'transfer_csv_template', 'transfer_form_options', 'transfer_queryset', 'update_warehouse_transfer',
    'validate_count_adjustment', 'with_stock_event', 'xlsx_response',
]
