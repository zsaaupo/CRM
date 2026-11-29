from dataclasses import dataclass

from accounting.services import PURCHASE_PAYMENT_VIEW, SALES_PAYMENT_VIEW, STATEMENT_VIEW
from sale.permissions import DELIVERY_VIEW


SALES_VIEW = ('sale.view_salesorder',)
PURCHASE_VIEW = ('purchase.view_purchaseorder',)
PARTY_VIEW = ('people.view_party',)
STOCK_VIEW = ('warehouse.view_stock', 'inventory.view_product')
BEST_SELLER_VIEW = (*SALES_VIEW, 'sale.view_salesorderitem', 'sale.view_salesreturn', 'sale.view_salesreturnitem')


@dataclass(frozen=True)
class ReportSpec:
    title: str
    section: str
    builder: str
    permissions: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    interval: str = ''
    chart: str = ''
    scoped: bool = True


PERIOD = ('start_date', 'end_date')
OVERVIEW = 'Overview'
SALES = 'Sales'
PURCHASING = 'Purchasing'
INVENTORY = 'Products & Stock'
PAYMENTS = 'Payments & Balances'
PEOPLE = 'People'

ANALYTICS_REPORTS = {
    'summary': ReportSpec('Summary Report', OVERVIEW, 'summary', fields=PERIOD),
    'best-seller': ReportSpec('Best Seller', INVENTORY, 'best_sellers', BEST_SELLER_VIEW,
                              (*PERIOD, 'q', 'unit', 'metric'), chart='bar'),
    'product': ReportSpec('Product Report', INVENTORY, 'products', STOCK_VIEW, ('q',)),
    'daily-sale': ReportSpec('Daily Sale', SALES, 'sales_trend', SALES_VIEW, PERIOD, 'day', 'column'),
    'monthly-sale': ReportSpec('Monthly Sale', SALES, 'sales_trend', SALES_VIEW, PERIOD, 'month', 'line'),
    'daily-purchase': ReportSpec('Daily Purchase', PURCHASING, 'purchases_trend', PURCHASE_VIEW, PERIOD, 'day', 'column'),
    'monthly-purchase': ReportSpec('Monthly Purchase', PURCHASING, 'purchases_trend', PURCHASE_VIEW, PERIOD, 'month', 'line'),
    'sale': ReportSpec('Sale Report', SALES, 'sales', SALES_VIEW, (*PERIOD, 'q')),
    'chalan': ReportSpec('Challan Report', SALES, 'chalans', DELIVERY_VIEW, (*PERIOD, 'q'), chart='donut'),
    'sale-chart': ReportSpec('Sale Report Chart', SALES, 'sales_trend', SALES_VIEW, (*PERIOD, 'interval'), 'day', 'line'),
    'payment': ReportSpec('Payment Report', PAYMENTS, 'payments', STATEMENT_VIEW, (*PERIOD, 'account', 'q'), chart='donut'),
    'purchase': ReportSpec('Purchase Report', PURCHASING, 'purchases', PURCHASE_VIEW, (*PERIOD, 'q')),
    'customer': ReportSpec('Customer Report', PEOPLE, 'customers', (*PARTY_VIEW, *SALES_VIEW), (*PERIOD, 'q'), chart='bar'),
    'customer-group': ReportSpec('Customer Group Report', PEOPLE, 'customer_groups',
                                 (*PARTY_VIEW, *SALES_VIEW, 'report.view_customergroup', 'report.view_customergroupmembership'),
                                 PERIOD, chart='bar'),
    'customer-due': ReportSpec('Customer Due Report', PAYMENTS, 'customer_due',
                               (*SALES_PAYMENT_VIEW, 'accounting.view_accounttransaction'), ('as_of', 'q')),
    'supplier': ReportSpec('Supplier Report', PEOPLE, 'suppliers', (*PARTY_VIEW, *PURCHASE_VIEW), (*PERIOD, 'q'), chart='bar'),
    'supplier-due': ReportSpec('Supplier Due Report', PAYMENTS, 'supplier_due',
                               (*PURCHASE_PAYMENT_VIEW, 'accounting.view_accounttransaction'), ('as_of', 'q')),
    'product-expiry': ReportSpec('Product Expiry Report', INVENTORY, 'expiry',
                                 (*STOCK_VIEW, 'report.view_productexpirylot'), ('expiry_through', 'q')),
    'product-quantity-alert': ReportSpec('Product Quantity Alert', INVENTORY, 'stock_alerts', STOCK_VIEW, ('threshold', 'q')),
    'daily-sale-objective': ReportSpec('Daily Sale Objective Report', SALES, 'daily_objectives',
                                        (*SALES_VIEW, 'report.view_dailysalesobjective'), PERIOD, chart='bar'),
    'user': ReportSpec('User Report', PEOPLE, 'users', (*SALES_VIEW, 'auth.view_user'), (*PERIOD, 'q'), chart='bar'),
    'biller': ReportSpec('Biller Report', PEOPLE, 'billers', PARTY_VIEW, ('q',), scoped=False),
}

SECTIONS = (OVERVIEW, SALES, PURCHASING, INVENTORY, PAYMENTS, PEOPLE)
