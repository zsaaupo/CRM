from django.db import migrations, models
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone


def backfill_task_actors(apps, schema_editor):
    alias = schema_editor.connection.alias
    Task = apps.get_model('task_management', 'Task')
    AuditLog = apps.get_model('audit_log', 'AuditLog')
    User = Task._meta.get_field('created_by').remote_field.model
    creator = User.objects.using(alias).filter(pk=OuterRef('created_by_id')).values('username')
    task_events = AuditLog.objects.using(alias).filter(
        resource='task_management.task',
        object_id=Cast(OuterRef('pk'), output_field=models.CharField()),
        action__in=['created', 'updated', 'reassigned', 'status_changed', 'archived'],
    ).exclude(actor='').order_by('-occurred_at', '-pk')
    created_actor = task_events.filter(action='created').values('actor')[:1]
    last_actor = task_events.values('actor')[:1]
    Task.objects.using(alias).update(
        create_by=Coalesce(Subquery(created_actor), Subquery(creator)),
        modified_by=Subquery(last_actor),
    )


class Migration(migrations.Migration):
    dependencies = [
        ('task_management', '0003_taskstatus_position'),
        ('audit_log', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='task', name='create_by', field=models.CharField(max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='task', name='modified_by', field=models.CharField(max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name='task', name='created_at', field=models.DateTimeField(default=timezone.now, editable=False),
        ),
        migrations.RunPython(backfill_task_actors, migrations.RunPython.noop),
    ]
