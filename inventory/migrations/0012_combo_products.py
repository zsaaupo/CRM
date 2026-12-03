from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import migrations, models


def seed_combo_type(apps, schema_editor):
    ProductType = apps.get_model('inventory', 'ProductType')
    Product = apps.get_model('inventory', 'Product')
    alias = schema_editor.connection.alias
    types = ProductType.objects.using(alias)
    existing = types.filter(code='combo').first()
    if existing and (existing.name != 'Combo' or Product.objects.using(alias).filter(product_type_id=existing.code).exists()):
        code = 'pos-combo'
        suffix = 2
        while types.filter(code=code).exists():
            code = f'pos-combo-{suffix}'
            suffix += 1
        types.create(code=code, name='Combo', uses_components=True)
    else:
        types.update_or_create(code='combo', defaults={'name': 'Combo', 'uses_components': True, 'is_active': True})


class Migration(migrations.Migration):
    dependencies = [('inventory', '0011_product_description_html')]

    operations = [
        migrations.AddField(
            model_name='producttype',
            name='uses_components',
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.CreateModel(
            name='ProductComponent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('quantity', models.DecimalField(decimal_places=6, max_digits=18, validators=[MinValueValidator(Decimal('0.000001'))])),
                ('combo', models.ForeignKey(on_delete=models.CASCADE, related_name='components', to='inventory.product')),
                ('product', models.ForeignKey(on_delete=models.PROTECT, related_name='combo_memberships', to='inventory.product')),
                ('unit', models.ForeignKey(on_delete=models.PROTECT, to='inventory.unitofmeasure')),
            ],
            options={'ordering': ['product_id'], 'constraints': [
                models.UniqueConstraint(fields=('combo', 'product'), name='inventory_combo_component_unique'),
                models.CheckConstraint(condition=~models.Q(combo=models.F('product')), name='inventory_combo_component_distinct'),
                models.CheckConstraint(condition=models.Q(quantity__gt=0), name='inventory_combo_component_positive'),
            ]},
        ),
        migrations.RunPython(seed_combo_type, migrations.RunPython.noop),
    ]
