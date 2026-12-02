from django.core.management.base import BaseCommand

from common.services.database_backups import run_backups


class Command(BaseCommand):
    help = 'Process the oldest queued database backup and remove expired backup files.'

    def handle(self, *args, **options):
        self.stdout.write(f'Processed {run_backups()} backup jobs.')
