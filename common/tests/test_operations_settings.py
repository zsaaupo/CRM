import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from audit_log.models import AuditLog
from common.models import DatabaseBackup, LanguageSettings
from common.services.database_backups import backup_file, process_backup, restore_backup


class OperationsSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(username='operations-admin')
        cls.staff = get_user_model().objects.create_user(username='operations-staff')

    def setUp(self):
        self.client.force_login(self.admin)

    def test_languages_enforce_enabled_default_and_honor_session_preference(self):
        config = reverse('common_pages:languages')
        preference = reverse('common_pages:language-preference')
        invalid = self.client.post(config, {'enabled_languages': ['en-us'], 'default_language': 'bn'})
        self.assertContains(invalid, 'Choose a default from the enabled languages.')
        self.assertFalse(LanguageSettings.objects.exists())
        self.assertRedirects(self.client.post(config, {'enabled_languages': ['en-us', 'bn'], 'default_language': 'bn'}),
                             config, fetch_redirect_response=False)
        self.client.force_login(self.staff)
        page = self.client.get(reverse('dashboard'))
        self.assertEqual(page.headers['Content-Language'], 'bn')
        self.assertContains(page, 'ড্যাশবোর্ড')
        self.assertEqual(self.client.get(config).status_code, 403)
        self.assertRedirects(self.client.post(preference, {'language': 'en-us'}), preference)
        self.assertEqual(self.client.get(reverse('dashboard')).headers['Content-Language'], 'en-us')

        LanguageSettings.objects.update(enabled_languages=['bn'])
        self.assertEqual(self.client.get(reverse('dashboard')).headers['Content-Language'], 'bn')

    def test_backup_permissions_idempotency_encryption_and_separate_restore(self):
        with TemporaryDirectory() as directory, override_settings(
            CRM_BACKUP_ROOT=Path(directory) / 'private', CRM_BACKUP_KEY='backup-test-key',
        ):
            source = Path(directory) / 'original.sqlite3'
            with closing(sqlite3.connect(source)) as database, database:
                database.execute('CREATE TABLE sample (name TEXT)')
                database.execute('INSERT INTO sample VALUES (?)', ('Example record',))

            url = reverse('common_pages:database-backups')
            payload = {'request_id': str(uuid4())}
            with patch('common.operations_pages.database_path', return_value=source), patch(
                'common.operations_pages.start_backup'
            ) as start, self.captureOnCommitCallbacks(execute=True):
                self.assertRedirects(self.client.post(url, payload), url)
                self.assertRedirects(self.client.post(url, payload), url)
            job = DatabaseBackup.objects.get()
            start.assert_called_once_with(job.pk)
            self.assertTrue(process_backup(job.pk, source=source))
            job.refresh_from_db()
            self.assertEqual(job.status, DatabaseBackup.Status.READY)
            self.assertEqual(len(job.sha256), 64)
            self.assertFalse(process_backup(job.pk, source=source))

            archive = backup_file(job.pk)
            self.assertNotIn(b'Example record', archive.read_bytes())
            destination = Path(directory) / 'restored.sqlite3'
            restore_backup(archive, destination)
            with closing(sqlite3.connect(destination)) as restored:
                self.assertEqual(restored.execute('SELECT name FROM sample').fetchall(), [('Example record',)])
            with self.assertRaises(ValueError):
                restore_backup(archive, source)
            with override_settings(CRM_BACKUP_KEY='different-key'), self.assertRaises(InvalidTag):
                restore_backup(archive, Path(directory) / 'unauthenticated.sqlite3')
            self.assertFalse((Path(directory) / 'unauthenticated.sqlite3').exists())

            download = reverse('common_pages:download-database-backup', args=[job.pk])
            self.staff.user_permissions.add(Permission.objects.get(
                content_type__app_label='common', codename='view_databasebackup',
            ))
            self.client.force_login(self.staff)
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(download).status_code, 403)
            self.client.force_login(self.admin)
            with closing(self.client.get(download)) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(b''.join(response.streaming_content), archive.read_bytes())
            self.assertTrue(AuditLog.objects.filter(resource='common.databasebackup', action='downloaded').exists())
