from account.permissions import has_role_permissions
from warehouse.scope import has_warehouse_scope

from .page_views import RAW_MATERIAL_CREATE_PERMISSIONS
from .permissions import BOM_CREATE, BOM_VIEW, PRODUCTION_CREATE, PRODUCTION_VIEW


def raw_material_navigation(request):
    user = request.user
    scoped = has_warehouse_scope(user)
    can_view = scoped and has_role_permissions(user, ('raw_material.view_rawmaterial',))
    boms = has_role_permissions(user, BOM_VIEW)
    production = scoped and has_role_permissions(user, PRODUCTION_VIEW)
    return {'raw_material_access': {
        'view': can_view,
        'add': can_view and has_role_permissions(user, RAW_MATERIAL_CREATE_PERMISSIONS),
        'boms': boms,
        'add_bom': boms and has_role_permissions(user, BOM_CREATE),
        'production': production,
        'add_production': production and has_role_permissions(user, PRODUCTION_CREATE),
    }}
