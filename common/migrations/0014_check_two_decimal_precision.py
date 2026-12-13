from decimal import Decimal

from django.db import migrations, models
from django.db.models.functions import Round


CENT = Decimal('0.01')
CONVERSION_FIELDS = {'conversion_factor', 'exchange_rate'}


def check_precision(apps, schema_editor):
    alias = schema_editor.connection.alias
    problems = []
    for model in apps.get_models():
        if model._meta.app_label not in PRECISION_APPS or not model._meta.managed:
            continue
        rows = model._base_manager.using(alias)
        for field in model._meta.local_fields:
            if (isinstance(field, models.DecimalField) and field.decimal_places > 2
                    and field.name not in CONVERSION_FIELDS):
                count = rows.exclude(**{field.name: Round(field.name, precision=2)}).exclude(
                    **{f'{field.name}__isnull': True},
                ).count()
                if count:
                    problems.append(f'{model._meta.label}.{field.name} ({count})')

    attempts = apps.get_model('common', 'PaymentAttempt')._base_manager.using(alias)
    if attempts.filter(status__in=['starting', 'pending', 'review']).exists():
        problems.append('unresolved POS online payments')

    tickets = apps.get_model('sale', 'POSTicket')._base_manager.using(alias).filter(
        order__isnull=True, cancelled=False,
    )
    for key, cart in tickets.values_list('pk', 'cart').iterator():
        values = [cart.get('tax_rate')]
        for line in cart.get('items', []):
            values.extend((line.get('quantity'), line.get('unit_discount')))
        if any(value is not None and Decimal(value) != Decimal(value).quantize(CENT) for value in values):
            problems.append(f'open POS ticket {key}')

    custom_fields = apps.get_model('inventory', 'ProductCustomField')._base_manager.using(alias)
    custom_values = apps.get_model('inventory', 'ProductCustomFieldValue')._base_manager.using(alias)
    custom_numbers = (
        (custom_fields.filter(kind='number', default_value__isnull=False), 'default_value'),
        (custom_values.filter(field__kind='number'), 'value'),
    )
    for rows, column in custom_numbers:
        for key, value in rows.values_list('pk', column).iterator():
            if value is not None and Decimal(value) != Decimal(value).quantize(CENT):
                problems.append(f'{rows.model._meta.label}.{column} (ID {key})')

    if problems:
        raise RuntimeError(
            'Two-decimal migration requires reconciling the following data first '
            '(counts are per field): ' + ', '.join(problems)
        )

    # Make stored drafts and custom numbers valid inputs under the new scale.
    for ticket in tickets.iterator():
        cart = ticket.cart
        if cart.get('tax_rate') is not None:
            cart['tax_rate'] = format(Decimal(cart['tax_rate']), '.2f')
        for line in cart.get('items', []):
            for key in ('quantity', 'unit_discount'):
                if line.get(key) is not None:
                    line[key] = format(Decimal(line[key]), '.2f')
        tickets.filter(pk=ticket.pk).update(cart=cart)

    for rows, column in custom_numbers:
        for key, value in rows.values_list('pk', column).iterator():
            if value is not None:
                rows.filter(pk=key).update(**{column: format(Decimal(value), '.2f')})


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0015_remove_accounttransaction_accounting_tx_one_source_and_more'),
        ('common', '0013_databasebackup_languagesettings'),
        ('hrm', '0016_designation_history'),
        ('inventory', '0013_variant_matrix'),
        ('purchase', '0008_received_line_rounding_adjustment'),
        ('raw_material', '0003_move_production'),
        ('report', '0001_initial'),
        ('sale', '0017_chalan_shipping_vat_chalan_shipping_vat_included_and_more'),
        ('tax_management', '0004_supplierinvoice_record_on'),
        ('warehouse', '0010_stock_counts'),
    ]

    operations = [migrations.RunPython(check_precision, migrations.RunPython.noop)]


PRECISION_APPS = {app for app, _ in Migration.dependencies}
