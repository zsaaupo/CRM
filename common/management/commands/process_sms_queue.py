from django.core.management.base import BaseCommand, CommandError

from common.services.sms_dispatch import process_queued_sms


class Command(BaseCommand):
    help = 'Send queued SMS and retry recipients whose gateway returned a rate limit.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=50)

    def handle(self, *args, **options):
        limit = options['limit']
        if limit < 1:
            raise CommandError('--limit must be positive.')
        count = process_queued_sms(limit=limit)
        self.stdout.write(f'Processed {count} SMS recipients.')
