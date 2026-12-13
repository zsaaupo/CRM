from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('purchase', '0007_purchaseorder_shipping_vat_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='purchaseorderitem',
            name='rounding_adjustment',
            field=models.DecimalField(
                decimal_places=2, default=Decimal('0.00'), editable=False, max_digits=16,
                help_text='Preserves the posted amount when a received line is converted to two decimal places.',
            ),
        ),
    ]
