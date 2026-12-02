import django.core.validators
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0009_product_is_in_house_production_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='ProductCustomField',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('create_by', models.CharField(max_length=255, null=True)),
                ('modified_by', models.CharField(max_length=255, null=True)),
                ('key', models.SlugField(max_length=40, unique=True)),
                ('label', models.CharField(max_length=120)),
                ('kind', models.CharField(
                    choices=[('text', 'Text'), ('number', 'Number'), ('textarea', 'Textarea'), ('select', 'Select'),
                             ('multi_select', 'Multi-select'), ('checkbox', 'Yes / No'), ('radio', 'Radio buttons'),
                             ('date', 'Date')],
                    max_length=16,
                )),
                ('options', models.JSONField(blank=True, default=list)),
                ('default_value', models.JSONField(blank=True, null=True)),
                ('grid_span', models.PositiveSmallIntegerField(default=6, validators=[
                    django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(12),
                ])),
                ('required', models.BooleanField(default=False)),
                ('admin_only', models.BooleanField(default=False)),
                ('is_active', models.BooleanField(default=True)),
            ],
            options={
                'ordering': ['pk'],
                'default_permissions': ('view', 'add', 'change'),
                'permissions': [('access_admin_productcustomfields', 'Can access admin-only product custom fields')],
                'constraints': [models.CheckConstraint(
                    condition=models.Q(grid_span__gte=1, grid_span__lte=12),
                    name='inventory_product_field_grid_span_range',
                )],
            },
        ),
        migrations.CreateModel(
            name='ProductCustomFieldValue',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('value', models.JSONField()),
                ('field', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                            to='inventory.productcustomfield')),
                ('product', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name='custom_field_values', to='inventory.product')),
            ],
            options={
                'default_permissions': (),
                'constraints': [models.UniqueConstraint(fields=('product', 'field'),
                                                        name='inventory_one_value_per_product_field')],
            },
        ),
    ]
