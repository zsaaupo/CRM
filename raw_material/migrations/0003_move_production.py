from decimal import Decimal

import django.core.validators
import django.db.models.deletion
import django.db.models.functions.text
import django.utils.timezone
from django.db import migrations, models
from django.db.migrations.recorder import MigrationRecorder

import raw_material.models


MOVED_MODELS = ('BillOfMaterials', 'BOMComponent', 'ProductionOrder', 'ProductionMaterialLine')


def update_model_labels(apps, database, old_label, new_label):
    content_types = apps.get_model('contenttypes', 'ContentType').objects.using(database)
    audit_logs = apps.get_model('audit_log', 'AuditLog').objects.using(database)

    # Keep the content type IDs so role and user permissions retain their existing grants.
    model_names = [name.lower() for name in MOVED_MODELS]
    content_types.filter(app_label=old_label, model__in=model_names).update(app_label=new_label)
    for name in model_names:
        audit_logs.filter(resource=f'{old_label}.{name}').update(resource=f'{new_label}.{name}')


def move_production_to_raw_material(apps, schema_editor):
    connection = schema_editor.connection
    production_models = [apps.get_model('raw_material', name) for name in MOVED_MODELS]
    tables = set(connection.introspection.table_names())
    legacy_tables = {f'manufacturing_{model._meta.model_name}' for model in production_models}
    existing_legacy_tables = legacy_tables & tables

    legacy_migration_applied = ('manufacturing', '0001_initial') in MigrationRecorder(connection).applied_migrations()
    if (legacy_migration_applied or existing_legacy_tables) and existing_legacy_tables != legacy_tables:
        raise RuntimeError('The legacy manufacturing schema is incomplete.')

    # A fresh installation has no legacy tables to adopt.
    for model in production_models:
        new_table = model._meta.db_table
        if existing_legacy_tables:
            schema_editor.alter_db_table(model, f'manufacturing_{model._meta.model_name}', new_table)
        else:
            schema_editor.create_model(model)

    update_model_labels(apps, connection.alias, 'manufacturing', 'raw_material')


def reverse_move_production(apps, schema_editor):
    connection = schema_editor.connection
    production_models = [apps.get_model('raw_material', name) for name in reversed(MOVED_MODELS)]
    applied = MigrationRecorder(connection).applied_migrations()

    # Restore legacy tables only where the retired app had an applied migration.
    if ('manufacturing', '0001_initial') in applied:
        for model in production_models:
            schema_editor.alter_db_table(model, model._meta.db_table, f'manufacturing_{model._meta.model_name}')
        update_model_labels(apps, connection.alias, 'raw_material', 'manufacturing')
    else:
        for model in production_models:
            schema_editor.delete_model(model)


class Migration(migrations.Migration):

    dependencies = [
        ('raw_material', '0002_raw_material_audit_fields'),
        ('inventory', '0009_product_is_in_house_production_and_more'),
        ('warehouse', '0010_stock_counts'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('audit_log', '0001_initial'),
    ]

    model_operations = [
        migrations.CreateModel(
            name='BillOfMaterials',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('create_by', models.CharField(max_length=255, null=True)),
                ('modified_by', models.CharField(max_length=255, null=True)),
                ('bom_code', models.CharField(default=raw_material.models.generate_bom_code, max_length=50, unique=True)),
                ('name', models.CharField(db_index=True, max_length=255)),
                ('base_output_qty', models.DecimalField(decimal_places=6, default=Decimal('1'), max_digits=18, validators=[django.core.validators.MinValueValidator(Decimal('0.000001'))])),
                ('is_active', models.BooleanField(default=True)),
                ('notes', models.TextField(blank=True)),
                ('finished_product', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='boms', to='inventory.product')),
            ],
            options={
                'verbose_name': 'bill of materials',
                'verbose_name_plural': 'bills of materials',
                'ordering': ['name', 'pk'],
            },
        ),
        migrations.CreateModel(
            name='BOMComponent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('create_by', models.CharField(max_length=255, null=True)),
                ('modified_by', models.CharField(max_length=255, null=True)),
                ('line_number', models.PositiveIntegerField()),
                ('qty_per_base_output', models.DecimalField(decimal_places=6, max_digits=18, validators=[django.core.validators.MinValueValidator(Decimal('0.000001'))])),
                ('wastage_percent', models.DecimalField(decimal_places=2, default=Decimal('0'), max_digits=5, validators=[django.core.validators.MinValueValidator(Decimal('0')), django.core.validators.MaxValueValidator(Decimal('100'))])),
                ('quantity_basis', models.CharField(choices=[('net', 'Net'), ('gross', 'Gross')], default='net', max_length=10)),
                ('issue_multiple', models.DecimalField(decimal_places=6, default=Decimal('0'), max_digits=18, validators=[django.core.validators.MinValueValidator(Decimal('0'))])),
                ('bom', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='components', to='raw_material.billofmaterials')),
                ('raw_material', models.ForeignKey(limit_choices_to={'product_type_id': 'raw-material'}, on_delete=django.db.models.deletion.PROTECT, related_name='bom_component_usages', to='inventory.product')),
                ('unit', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='bom_components', to='inventory.unitofmeasure')),
            ],
            options={
                'verbose_name': 'BOM component',
                'ordering': ['line_number', 'pk'],
            },
        ),
        migrations.CreateModel(
            name='ProductionOrder',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('create_by', models.CharField(max_length=255, null=True)),
                ('modified_by', models.CharField(max_length=255, null=True)),
                ('order_number', models.CharField(default=raw_material.models.generate_production_number, editable=False, max_length=50, unique=True)),
                ('planned_qty', models.DecimalField(decimal_places=6, max_digits=18, validators=[django.core.validators.MinValueValidator(Decimal('0.000001'))])),
                ('actual_good_qty', models.DecimalField(blank=True, decimal_places=6, max_digits=18, null=True, validators=[django.core.validators.MinValueValidator(Decimal('0'))])),
                ('order_date', models.DateField(default=django.utils.timezone.localdate)),
                ('notes', models.TextField(blank=True)),
                ('is_completed', models.BooleanField(default=False, editable=False)),
                ('completed_at', models.DateTimeField(blank=True, editable=False, null=True)),
                ('bom', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='production_orders', to='raw_material.billofmaterials')),
                ('finished_product', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='production_orders', to='inventory.product')),
                ('warehouse', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='production_orders', to='warehouse.warehouse')),
            ],
            options={
                'verbose_name': 'production order',
                'ordering': ['-order_date', '-pk'],
            },
        ),
        migrations.CreateModel(
            name='ProductionMaterialLine',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('create_by', models.CharField(max_length=255, null=True)),
                ('modified_by', models.CharField(max_length=255, null=True)),
                ('line_number', models.PositiveIntegerField()),
                ('planned_qty', models.DecimalField(decimal_places=6, max_digits=18, validators=[django.core.validators.MinValueValidator(Decimal('0.000001'))])),
                ('actual_qty', models.DecimalField(blank=True, decimal_places=6, max_digits=18, null=True, validators=[django.core.validators.MinValueValidator(Decimal('0'))])),
                ('raw_material', models.ForeignKey(limit_choices_to={'product_type_id': 'raw-material'}, on_delete=django.db.models.deletion.PROTECT, related_name='production_material_lines', to='inventory.product')),
                ('unit', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='production_material_lines', to='inventory.unitofmeasure')),
                ('production_order', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='items', to='raw_material.productionorder')),
            ],
            options={
                'verbose_name': 'production material line',
                'ordering': ['line_number', 'pk'],
            },
        ),
        migrations.AddConstraint(
            model_name='billofmaterials',
            constraint=models.UniqueConstraint(django.db.models.functions.text.Lower(django.db.models.functions.text.Trim('bom_code')), name='mfg_bom_code_ci_unique'),
        ),
        migrations.AddConstraint(
            model_name='billofmaterials',
            constraint=models.CheckConstraint(condition=models.Q(('base_output_qty__gt', 0)), name='mfg_bom_base_output_positive'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.UniqueConstraint(fields=('bom', 'line_number'), name='mfg_bom_component_line_unique'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.UniqueConstraint(fields=('bom', 'raw_material'), name='mfg_bom_component_material_unique'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.CheckConstraint(condition=models.Q(('line_number__gt', 0)), name='mfg_bom_component_line_positive'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.CheckConstraint(condition=models.Q(('qty_per_base_output__gt', 0)), name='mfg_bom_component_qty_positive'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.CheckConstraint(condition=models.Q(('wastage_percent__gte', 0), ('wastage_percent__lte', 100)), name='mfg_bom_component_wastage_bounds'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.CheckConstraint(condition=models.Q(('quantity_basis__in', ['net', 'gross'])), name='mfg_bom_component_basis_valid'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.CheckConstraint(condition=models.Q(('quantity_basis', 'gross'), ('wastage_percent__gte', 100), _negated=True), name='mfg_bom_component_gross_lt_100'),
        ),
        migrations.AddConstraint(
            model_name='bomcomponent',
            constraint=models.CheckConstraint(condition=models.Q(('issue_multiple__gte', 0)), name='mfg_bom_component_multiple_nonneg'),
        ),
        migrations.AddConstraint(
            model_name='productionorder',
            constraint=models.CheckConstraint(condition=models.Q(('planned_qty__gt', 0)), name='mfg_production_planned_positive'),
        ),
        migrations.AddConstraint(
            model_name='productionorder',
            constraint=models.CheckConstraint(condition=models.Q(('actual_good_qty__isnull', True), ('actual_good_qty__gte', 0), _connector='OR'), name='mfg_production_actual_nonneg'),
        ),
        migrations.AddConstraint(
            model_name='productionmaterialline',
            constraint=models.UniqueConstraint(fields=('production_order', 'line_number'), name='mfg_prod_line_unique'),
        ),
        migrations.AddConstraint(
            model_name='productionmaterialline',
            constraint=models.UniqueConstraint(fields=('production_order', 'raw_material'), name='mfg_prod_material_unique'),
        ),
        migrations.AddConstraint(
            model_name='productionmaterialline',
            constraint=models.CheckConstraint(condition=models.Q(('line_number__gt', 0)), name='mfg_prod_line_positive'),
        ),
        migrations.AddConstraint(
            model_name='productionmaterialline',
            constraint=models.CheckConstraint(condition=models.Q(('planned_qty__gt', 0)), name='mfg_prod_planned_positive'),
        ),
        migrations.AddConstraint(
            model_name='productionmaterialline',
            constraint=models.CheckConstraint(condition=models.Q(('actual_qty__isnull', True), ('actual_qty__gte', 0), _connector='OR'), name='mfg_prod_actual_nonneg'),
        ),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(state_operations=model_operations),
        migrations.RunPython(move_production_to_raw_material, reverse_move_production),
    ]
