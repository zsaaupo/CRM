import sqlite3

from cryptography.exceptions import InvalidTag
from django.core.management.base import BaseCommand, CommandError

from common.services.database_backups import restore_backup


class Command(BaseCommand):
    help = 'Verify and decrypt a CRM archive into a new, separate SQLite file.'

    def add_arguments(self, parser):
        parser.add_argument('archive')
        parser.add_argument('destination')

    def handle(self, *args, **options):
        try:
            restore_backup(options['archive'], options['destination'])
        except InvalidTag as exc:
            raise CommandError('The backup could not be authenticated with the configured backup key.') from exc
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write('Backup verified and restored to the requested new file.')
