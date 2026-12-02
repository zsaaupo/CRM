import django.core.validators
from django.db import migrations, models


def order_existing_statuses(apps, schema_editor):
    statuses = apps.get_model('task_management', 'TaskStatus').objects.using(schema_editor.connection.alias)
    existing = list(statuses.order_by('pk'))
    default_statuses = [('to-do', 'To do'), ('in-progress', 'In progress'), ('done', 'Done')]
    is_default_workflow = [(status.code, status.name) for status in existing] == default_statuses
    default_names = {'to-do': 'Init', 'done': 'Completed'} if is_default_workflow else {}
    for position, status in enumerate(existing, start=1):
        statuses.filter(pk=status.pk).update(position=position, name=default_names.get(status.code, status.name))
    if is_default_workflow:
        statuses.create(code='declined', name='Declined', position=4)


class Migration(migrations.Migration):
    dependencies = [('task_management', '0002_taskstatus_shared_fields')]

    operations = [
        migrations.AddField(
            model_name='taskstatus', name='position', field=models.PositiveIntegerField(null=True),
        ),
        migrations.RunPython(order_existing_statuses, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='taskstatus',
            name='position',
            field=models.PositiveIntegerField(unique=True, validators=[django.core.validators.MinValueValidator(1)]),
        ),
        migrations.AddConstraint(
            model_name='taskstatus',
            constraint=models.CheckConstraint(condition=models.Q(position__gte=1), name='task_status_position_positive'),
        ),
        migrations.AlterModelOptions(
            name='taskstatus',
            options={'ordering': ['position', 'pk'], 'verbose_name_plural': 'task statuses'},
        ),
    ]
