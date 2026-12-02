import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sale', '0013_delivery_postings'),
        ('warehouse', '0010_stock_counts'),
    ]

    operations = [
        migrations.CreateModel(
            name='PosSettings',
            fields=[
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('create_by', models.CharField(max_length=255, null=True)),
                ('modified_by', models.CharField(max_length=255, null=True)),
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('featured_only', models.BooleanField(default=False)),
                ('default_warehouse', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='warehouse.warehouse',
                )),
            ],
            options={
                'verbose_name': 'POS settings',
                'verbose_name_plural': 'POS settings',
                'default_permissions': ('view', 'change'),
                'constraints': [models.CheckConstraint(condition=models.Q(id=1), name='sale_possettings_singleton')],
            },
        ),
    ]
