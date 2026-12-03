from django.db import migrations

import inventory.product_descriptions


class Migration(migrations.Migration):
    dependencies = [
        ('inventory', '0010_product_custom_fields'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='description_html',
            field=inventory.product_descriptions.HTMLField(blank=True, null=True),
        ),
    ]
