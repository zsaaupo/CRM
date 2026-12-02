from itertools import count

from django.db import migrations, models
from django.utils import timezone
from django.utils.text import slugify


def populate_codes(apps, schema_editor):
    TaskStatus = apps.get_model('task_management', 'TaskStatus')
    statuses = TaskStatus.objects.using(schema_editor.connection.alias)
    max_length = TaskStatus._meta.get_field('code').max_length
    used_codes = set()
    for status in statuses.order_by('pk').iterator():
        base = slugify(status.name)[:max_length].rstrip('-_') or 'status'
        code = base
        for number in count(2):
            if code not in used_codes:
                break
            suffix = f'-{number}'
            code = f'{base[:max_length - len(suffix)]}{suffix}'
        statuses.filter(pk=status.pk).update(code=code)
        used_codes.add(code)


class Migration(migrations.Migration):
    dependencies = [('task_management', '0001_initial')]

    operations = [
        migrations.AlterModelOptions(
            name='taskstatus',
            options={'ordering': ['pk'], 'verbose_name_plural': 'task statuses'},
        ),
        migrations.AddField(
            model_name='taskstatus', name='code', field=models.SlugField(max_length=32, null=True),
        ),
        migrations.AddField(
            model_name='taskstatus', name='description', field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name='taskstatus', name='created_at', field=models.DateTimeField(default=timezone.now, editable=False),
        ),
        migrations.AddField(
            model_name='taskstatus', name='updated_at', field=models.DateTimeField(auto_now=True),
        ),
        migrations.AddField(
            model_name='taskstatus', name='create_by', field=models.CharField(max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='taskstatus', name='modified_by', field=models.CharField(max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name='taskstatus', name='name', field=models.CharField(max_length=100),
        ),
        migrations.RunPython(populate_codes, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='taskstatus', name='code', field=models.SlugField(max_length=32, unique=True),
        ),
    ]
