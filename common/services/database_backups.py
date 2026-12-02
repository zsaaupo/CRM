import hashlib
import logging
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes
from django.conf import settings
from django.db import connections
from django.utils import timezone

from common.models import DatabaseBackup


BACKUP_VIEW = ('common.view_databasebackup',)
BACKUP_CREATE = (*BACKUP_VIEW, 'common.add_databasebackup')
BACKUP_DOWNLOAD = (*BACKUP_VIEW, 'common.download_databasebackup')
MAGIC = b'CRMDB01'
CHUNK_SIZE = 1024 * 1024
RETENTION = timedelta(days=7)
BACKUP_TIMEOUT = timedelta(hours=2)
logger = logging.getLogger(__name__)


def _configured_database_path():
    config = settings.DATABASES['default']
    name = str(config.get('NAME', ''))
    if config['ENGINE'] != 'django.db.backends.sqlite3' or not name or name == ':memory:' or name.startswith('file:'):
        return None
    return Path(name).resolve()


def database_path():
    path = _configured_database_path()
    return path if path is not None and path.is_file() else None


def backup_directory():
    root = Path(settings.CRM_BACKUP_ROOT).resolve()
    public = (settings.MEDIA_ROOT, settings.STATIC_ROOT, *settings.STATICFILES_DIRS)
    if any(root.is_relative_to(Path(path).resolve()) for path in public if path):
        raise ValueError('Database backups require a private directory outside media and static files.')
    return root


def backup_file(job_id):
    return backup_directory() / f'{job_id}.crmbackup'


def _key():
    secret = (settings.CRM_BACKUP_KEY or settings.SECRET_KEY).encode('utf-8')
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b'crm-database-backup-v1').derive(secret)


def _sqlite_snapshot(source, destination):
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=30)) as original, closing(
        sqlite3.connect(destination)
    ) as snapshot:
        original.backup(snapshot, pages=256, sleep=0.05)
        if snapshot.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('SQLite did not pass its integrity check.')


def _encrypt(source, destination):
    nonce = os.urandom(12)
    encryptor = Cipher(algorithms.AES(_key()), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(MAGIC)
    checksum = hashlib.sha256()
    with source.open('rb') as content, destination.open('xb') as artifact:
        header = MAGIC + nonce
        checksum.update(header)
        artifact.write(header)
        while block := content.read(CHUNK_SIZE):
            encrypted = encryptor.update(block)
            checksum.update(encrypted)
            artifact.write(encrypted)
        tail = encryptor.finalize() + encryptor.tag
        checksum.update(tail)
        artifact.write(tail)
    return checksum.hexdigest()


def _decrypt(source, destination):
    with source.open('rb') as artifact, destination.open('xb') as snapshot:
        header = artifact.read(len(MAGIC) + 12)
        remaining = source.stat().st_size - len(header) - 16
        if not header.startswith(MAGIC) or len(header) != len(MAGIC) + 12 or remaining <= 0:
            raise ValueError('This is not a CRM database backup.')
        artifact.seek(-16, os.SEEK_END)
        decryptor = Cipher(algorithms.AES(_key()), modes.GCM(header[len(MAGIC):], artifact.read(16))).decryptor()
        decryptor.authenticate_additional_data(MAGIC)
        artifact.seek(len(header))
        while remaining:
            block = artifact.read(min(CHUNK_SIZE, remaining))
            if not block:
                raise ValueError('The backup file is incomplete.')
            snapshot.write(decryptor.update(block))
            remaining -= len(block)
        snapshot.write(decryptor.finalize())


def restore_backup(source, destination):
    """Authenticate and verify an archive before creating a separate SQLite file."""
    source, destination = Path(source).resolve(strict=True), Path(destination).resolve()
    if destination == _configured_database_path() or destination.exists():
        raise ValueError('Choose a new file outside the live database.')
    with TemporaryDirectory(dir=destination.parent) as jobdir:
        verified = Path(jobdir) / 'verified.sqlite3'
        _decrypt(source, verified)
        with closing(sqlite3.connect(verified.as_uri() + '?mode=ro', uri=True)) as connection:
            if connection.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise ValueError('The restored database did not pass its integrity check.')
        with destination.open('xb') as target:
            try:
                with verified.open('rb') as snapshot:
                    shutil.copyfileobj(snapshot, target)
                target.flush()
            except OSError:
                target.close()
                destination.unlink(missing_ok=True)
                raise


def process_backup(job_id, *, source=None):
    rows = DatabaseBackup.objects.filter(pk=job_id)
    status = DatabaseBackup.Status
    started = timezone.now()
    if not rows.filter(status=status.QUEUED).update(status=status.RUNNING, started_at=started):
        return False
    running = rows.filter(status=status.RUNNING, started_at=started)
    try:
        source = Path(source) if source else database_path()
        if source is None:
            raise ValueError('Backups require the configured SQLite database file.')
        root = backup_directory()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=root) as jobdir:
            temporary = Path(jobdir)
            raw, archive = temporary / 'snapshot.sqlite3', temporary / 'snapshot.crmbackup'
            _sqlite_snapshot(source.resolve(), raw)
            checksum = _encrypt(raw, archive)
            size = archive.stat().st_size
            archive.replace(backup_file(job_id))
        now = timezone.now()
        if running.update(status=status.READY, finished_at=now, expires_at=now + RETENTION, sha256=checksum, size=size):
            record_backup_outcome(job_id, 'completed')
        else:
            backup_file(job_id).unlink(missing_ok=True)
    except Exception:
        logger.exception('Database backup job %s failed.', job_id)
        if running.update(status=status.FAILED, finished_at=timezone.now(),
                          detail='Could not create the backup. Check the server log.'):
            record_backup_outcome(job_id, 'failed')
    return True


def record_backup_outcome(job_id, action):
    from audit_log.services.services import record_activity

    job = DatabaseBackup.objects.select_related('requested_by').get(pk=job_id)
    record_activity(job, action, actor=job.requested_by)


def run_backups(limit=1):
    status = DatabaseBackup.Status
    now = timezone.now()
    stale = DatabaseBackup.objects.filter(status=status.RUNNING, started_at__lt=now - BACKUP_TIMEOUT)
    for job_id in stale.values_list('pk', flat=True):
        if stale.filter(pk=job_id).update(status=status.FAILED, finished_at=now,
                                         detail='The backup worker stopped. Request a new backup.'):
            backup_file(job_id).unlink(missing_ok=True)
            record_backup_outcome(job_id, 'failed')
    for job_id in DatabaseBackup.objects.filter(status=status.READY, expires_at__lte=now).values_list('pk', flat=True):
        backup_file(job_id).unlink(missing_ok=True)
        DatabaseBackup.objects.filter(pk=job_id, status=status.READY).update(status=status.EXPIRED)
    count = 0
    queued = DatabaseBackup.objects.filter(status=status.QUEUED).order_by('created_at').values_list('pk', flat=True)[:limit]
    for job_id in list(queued):
        count += bool(process_backup(job_id))
    return count


def _background_backup(job_id):
    try:
        process_backup(job_id)
    finally:
        connections.close_all()


def start_backup(job_id):
    try:
        Thread(target=_background_backup, args=(job_id,), name='crm-database-backup', daemon=True).start()
    except RuntimeError:
        logger.warning('Backup job %s remains queued for the backup worker.', job_id)
