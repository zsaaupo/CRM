from account.permissions import has_role_permissions
from warehouse.scope import has_warehouse_scope

from .permissions import BOM_CREATE, BOM_VIEW, PRODUCTION_CREATE, PRODUCTION_VIEW


def manufacturing_navigation(request):
    user = request.user
    scoped = has_warehouse_scope(user)
    boms = has_role_permissions(user, BOM_VIEW)
    production = scoped and has_role_permissions(user, PRODUCTION_VIEW)
    return {'manufacturing_access': {
        'boms': boms,
        'add_bom': boms and has_role_permissions(user, BOM_CREATE),
        'production': production,
        'add_production': production and has_role_permissions(user, PRODUCTION_CREATE),
    }}
