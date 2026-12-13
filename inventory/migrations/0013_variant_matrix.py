from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('inventory', '0012_combo_products')]

    operations = [
        migrations.AddField('product', 'has_variants', models.BooleanField(default=False, editable=False)),
        migrations.AddField('product', 'variant_options', models.JSONField(blank=True, default=list, editable=False)),
        migrations.AddField('product', 'variant_version', models.PositiveIntegerField(default=0, editable=False)),
        migrations.AddField('product', 'variant_key', models.TextField(blank=True, editable=False)),
        migrations.AddField('product', 'variant_auto_sku', models.BooleanField(default=False, editable=False)),
        migrations.AddField(
            'product', 'variant_cost_adjustment',
            models.DecimalField(decimal_places=4, default=Decimal('0'), editable=False, max_digits=18),
        ),
        migrations.AddField(
            'product', 'variant_price_adjustment',
            models.DecimalField(decimal_places=4, default=Decimal('0'), editable=False, max_digits=18),
        ),
        migrations.AddField('product', 'variant_retired', models.BooleanField(default=False, editable=False)),
        migrations.AddConstraint(
            'product', models.CheckConstraint(
                condition=models.Q(has_variants=False) | models.Q(variant_of__isnull=True, is_in_house_production=False),
                name='inventory_product_variant_parent_valid',
            ),
        ),
        migrations.AddConstraint(
            'product', models.CheckConstraint(
                condition=models.Q(variant_key='') | models.Q(variant_of__isnull=False),
                name='inventory_product_variant_key_has_parent',
            ),
        ),
        migrations.AddConstraint(
            'product', models.UniqueConstraint(
                fields=('variant_of', 'variant_key'), condition=~models.Q(variant_key=''),
                name='inventory_product_variant_combination_unique',
            ),
        ),
    ]
