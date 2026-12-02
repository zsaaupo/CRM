SALES_VIEW = ('sale.view_salesorder',)
SALES_ADD_PERMISSIONS = ('sale.add_salesorder', 'sale.add_salesorderitem')
SALES_CREATE_PERMISSIONS = (
    'sale.view_salesorder', 'sale.add_salesorder', 'sale.add_salesorderitem',
)
SALES_EDIT_PERMISSIONS = (
    'sale.view_salesorder', 'sale.change_salesorder', 'sale.view_salesorderitem',
    'sale.add_salesorderitem', 'sale.change_salesorderitem', 'sale.delete_salesorderitem',
)

CHALAN_VIEW = ('sale.view_chalan',)
CHALAN_ITEM_VIEW = ('sale.view_chalanitem',)
CHALAN_ADD = ('sale.add_chalan', 'sale.add_chalanitem')
CHALAN_CREATE = (*CHALAN_VIEW, *CHALAN_ADD)
CHALAN_EDIT = (*CHALAN_VIEW, *CHALAN_ITEM_VIEW, 'sale.change_chalan',
               'sale.add_chalanitem', 'sale.change_chalanitem', 'sale.delete_chalanitem')
CHALAN_DELETE = ('sale.delete_chalan', 'sale.delete_chalanitem')

PACKING_SLIP_VIEW = (*CHALAN_VIEW, 'sale.view_packingslip')
PACKING_SLIP_PRINT = (*PACKING_SLIP_VIEW, *CHALAN_ITEM_VIEW)
PACKING_SLIP_GENERATE = (*PACKING_SLIP_PRINT, 'sale.add_packingslip')

COURIER_VIEW = ('sale.view_courier',)
COURIER_CREATE = (*COURIER_VIEW, 'sale.add_courier')
COURIER_EDIT = (*COURIER_VIEW, 'sale.change_courier')

DELIVERY_VIEW = (*CHALAN_VIEW, 'sale.view_delivery')
DELIVERY_ASSIGN = (*DELIVERY_VIEW, 'sale.add_delivery')
DELIVERY_CHANGE = (*DELIVERY_VIEW, 'sale.change_delivery')

SOURCE_PERMISSIONS = ('sale.view_salesorder', 'sale.view_salesorderitem')
RETURN_VIEW = ('sale.view_salesreturn',)
RETURN_WRITE = (*SOURCE_PERMISSIONS, 'sale.add_salesreturn', 'sale.add_salesreturnitem')
RETURN_CREATE = (*RETURN_VIEW, *RETURN_WRITE)
RETURN_EDIT = (*RETURN_VIEW, *SOURCE_PERMISSIONS, 'sale.change_salesreturn', 'sale.view_salesreturnitem',
               'sale.add_salesreturnitem', 'sale.change_salesreturnitem', 'sale.delete_salesreturnitem')

QUOTE_VIEW = ('sale.view_salesquotation',)
ITEM_VIEW = ('sale.view_salesquotationitem',)
QUOTE_DETAIL = (*QUOTE_VIEW, *ITEM_VIEW)
QUOTE_ADD = ('sale.add_salesquotation', 'sale.add_salesquotationitem')
QUOTE_EDIT = (*QUOTE_DETAIL, 'sale.change_salesquotation', 'sale.add_salesquotationitem',
              'sale.change_salesquotationitem', 'sale.delete_salesquotationitem')
QUOTE_DELETE = ('sale.delete_salesquotation', 'sale.delete_salesquotationitem')
ACTION_PERMISSIONS = {
    'issue': (*QUOTE_DETAIL, 'sale.issue_salesquotation'),
    'accept': (*QUOTE_DETAIL, 'sale.respond_salesquotation'),
    'decline': (*QUOTE_DETAIL, 'sale.respond_salesquotation'),
    'convert': (*QUOTE_DETAIL, 'sale.convert_salesquotation', 'sale.add_salesorder', 'sale.add_salesorderitem'),
    'revise': (*QUOTE_DETAIL, *QUOTE_ADD, 'sale.change_salesquotation'),
}

POS_PERMS = ('sale.view_salesorder', 'sale.view_salesorderitem', 'sale.add_salesorder',
             'sale.add_salesorderitem', 'sale.change_salesorder')

POS_SETTINGS_VIEW = ('sale.view_possettings',)
POS_SETTINGS_CHANGE = (*POS_SETTINGS_VIEW, 'sale.change_possettings')


def can_access_pos_settings(user, permissions=POS_SETTINGS_VIEW):
    from rest_framework.exceptions import PermissionDenied

    from account.permissions import has_role_permissions
    from warehouse.scope import all_warehouse_access, warehouse_scope

    if not has_role_permissions(user, permissions):
        return False
    try:
        return all_warehouse_access(warehouse_scope(user))
    except PermissionDenied:
        return False
