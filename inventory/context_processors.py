from django.urls import reverse

from .catalog import RESOURCES, SETTINGS_RESOURCES


def inventory_navigation(request):
    if not request.user.is_authenticated:
        return {'inventory_menu': []}
    menu = []
    for resource in RESOURCES:
        if resource not in SETTINGS_RESOURCES and request.user.has_perm(resource.permission('view')):
            menu.append({
                'key': resource.key,
                'label': f'{resource.singular.capitalize()} list',
                'list_url': reverse(f'inventory_pages:{resource.key}-list'),
                'add_url': reverse(f'inventory_pages:add-{resource.key}'),
                'can_add': request.user.has_perm(resource.permission('add')),
            })
    return {'inventory_menu': menu}
