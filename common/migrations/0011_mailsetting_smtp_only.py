from django.db import migrations, models


def normalize_mail_driver(apps, schema_editor):
    mail_setting = apps.get_model('common', 'MailSetting')
    mail_setting.objects.using(schema_editor.connection.alias).exclude(mail_driver='smtp').update(mail_driver='smtp')


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0010_sms_gateway_settings_and_delivery_log'),
    ]

    operations = [
        migrations.RunPython(normalize_mail_driver, reverse_code=migrations.RunPython.noop),
        migrations.AlterField(
            model_name='mailsetting',
            name='mail_driver',
            field=models.CharField(choices=[('smtp', 'SMTP')], default='smtp', max_length=16),
        ),
    ]
