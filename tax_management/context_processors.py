from warehouse.scope import has_warehouse_scope

from .page_views import tax_links


def tax_navigation(request):
    return {'tax_access': bool(tax_links(request.user)) and has_warehouse_scope(request.user)}
