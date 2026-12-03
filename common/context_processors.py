from dataclasses import dataclass
from typing import Callable

from django.urls import reverse
from django.utils.translation import gettext

from account.permissions import ACCESS_RULES
from inventory.catalog import SETTINGS_RESOURCES
from inventory.services.custom_fields import VIEW_PRODUCT_CUSTOM_FIELDS
from sale.permissions import POS_SETTINGS_VIEW, can_access_pos_settings
from sale.settings_pages import REWARD_VIEW, SALES_SETTINGS, scoped_table_access

from .localization import LANGUAGE_VIEW
from .services.branding import VIEW_LOGO, current_logo_revision, logo_url
from .services.database_backups import BACKUP_VIEW
from .services.mail_settings import VIEW_MAIL_SETTINGS
from .services.payment_checkout import POS_PAYMENT_VIEW
from .services.payment_gateways import VIEW_GATEWAYS, VIEW_SCOPES
from .services.sms_dispatch import SEND_SMS, VIEW_SMS_TEMPLATES
from .services.sms_gateways import VIEW_SMS_GATEWAYS


@dataclass(frozen=True)
class SettingsLink:
    title: str
    view: str
    permissions: tuple[str, ...]
    related_views: tuple[str, ...] = ()
    access_check: Callable | None = None


SETTINGS_SECTIONS = (
    ('General', (
        SettingsLink('Logo', 'common_pages:logo-settings', (VIEW_LOGO,)),
        SettingsLink('Languages', 'common_pages:languages', LANGUAGE_VIEW),
    )),
    ('Accounts & Access', (
        SettingsLink('Role list', 'account_pages:role-list', ACCESS_RULES['view_roles'],
                     ('account_pages:role-permissions',)),
        SettingsLink('Add role', 'account_pages:add-role', ACCESS_RULES['add_role']),
    )),
    ('Inventory', (
        *(SettingsLink(resource.plural.capitalize(), f'inventory_pages:{resource.key}-list',
                       (resource.permission('view'),),
                       (f'inventory_pages:add-{resource.key}', f'inventory_pages:edit-{resource.key}'))
          for resource in SETTINGS_RESOURCES),
        SettingsLink('Print barcodes', 'inventory_pages:print-barcodes', ('inventory.view_product',)),
        SettingsLink('Custom fields', 'common_pages:custom-fields', VIEW_PRODUCT_CUSTOM_FIELDS,
                     ('common_pages:add-custom-field', 'common_pages:edit-custom-field')),
    )),
    ('Sales & Purchasing', (
        SettingsLink('POS settings', 'common_pages:pos-settings', POS_SETTINGS_VIEW, access_check=can_access_pos_settings),
        *(SettingsLink(spec.title, f'common_pages:{key}', spec.permissions(),
                       (f'common_pages:{key}-add', f'common_pages:{key}-edit'),
                       access_check=scoped_table_access if key == 'pos-tables' else None)
          for key, spec in SALES_SETTINGS.items()),
        SettingsLink('Reward points', 'common_pages:reward-points', REWARD_VIEW,
                     access_check=lambda user: can_access_pos_settings(user, REWARD_VIEW)),
        SettingsLink('Trade status setting', 'common_pages:trade-status-list', ('common.view_tradestatus',),
                     ('common_pages:add-trade-status', 'common_pages:edit-trade-status')),
    )),
    ('Communications', (
        SettingsLink('Email settings', 'common_pages:mail-settings', VIEW_MAIL_SETTINGS),
        SettingsLink('SMS gateways', 'common_pages:sms-gateways', VIEW_SMS_GATEWAYS),
        SettingsLink('SMS templates', 'common_pages:sms-templates', VIEW_SMS_TEMPLATES,
                     ('common_pages:add-sms-template', 'common_pages:edit-sms-template')),
        SettingsLink('Create SMS', 'common_pages:create-sms', SEND_SMS, ('common_pages:sms-dispatch',)),
    )),
    ('Payments', (
        SettingsLink('Payment scopes', 'common_pages:payment-scopes', VIEW_SCOPES),
        SettingsLink('Payment gateways', 'common_pages:payment-gateways', VIEW_GATEWAYS),
        SettingsLink('Payment review', 'common_pages:payment-review', (POS_PAYMENT_VIEW,)),
    )),
    ('Operations', (
        SettingsLink('Backup database', 'common_pages:database-backups', BACKUP_VIEW),
    )),
)


def settings_navigation(request):
    revision = current_logo_revision()
    user = request.user
    match = request.resolver_match
    current_view = match.view_name if match else None
    menu = []
    settings_menu_current = False
    if user.is_authenticated:
        for title, entries in SETTINGS_SECTIONS:
            links = []
            for entry in entries:
                if user.has_perms(entry.permissions) and (entry.access_check is None or entry.access_check(user)):
                    current = current_view == entry.view or current_view in entry.related_views
                    settings_menu_current |= current
                    links.append({'title': gettext(entry.title), 'url': reverse(entry.view), 'current': current})
            if links:
                menu.append({'title': gettext(title), 'links': links})
    return {
        'erp_logo_url': logo_url(revision),
        'erp_sidebar_logo_url': logo_url(revision, sidebar=True),
        'settings_menu': menu,
        'settings_menu_current': settings_menu_current,
    }
