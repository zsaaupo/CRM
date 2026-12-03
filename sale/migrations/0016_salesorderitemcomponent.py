from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('inventory', '0012_combo_products'),
        ('sale', '0015_possettings_table_management_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='SalesOrderItemComponent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('quantity', models.DecimalField(decimal_places=6, max_digits=18, validators=[MinValueValidator(Decimal('0.000001'))])),
                ('product', models.ForeignKey(on_delete=models.PROTECT, to='inventory.product')),
                ('sale_item', models.ForeignKey(on_delete=models.CASCADE, related_name='combo_components', to='sale.salesorderitem')),
                ('unit', models.ForeignKey(on_delete=models.PROTECT, to='inventory.unitofmeasure')),
            ],
            options={'ordering': ['product_id'], 'constraints': [
                models.UniqueConstraint(fields=('sale_item', 'product'), name='sale_combo_component_unique'),
                models.CheckConstraint(condition=models.Q(quantity__gt=0), name='sale_combo_component_positive'),
            ]},
        ),
    ]
