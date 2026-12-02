from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone
from rest_framework.exceptions import APIException

from common.models import PaymentAttempt
from common.services.payment_checkout import refresh_attempt


class Command(BaseCommand):
    help = 'Recheck unresolved gateway payments after a missed provider notification.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=20)

    def handle(self, *args, **options):
        status = PaymentAttempt.Status
        attempts = PaymentAttempt.objects.filter(
            status__in=(status.STARTING, status.PENDING, status.CANCELLED, status.FAILED),
            created_at__gte=timezone.now() - timedelta(days=7),
        ).order_by('updated_at', 'pk')[:max(0, options['limit'])]
        for attempt in list(attempts):
            try:
                updated = refresh_attempt(attempt)
                self.stdout.write(f'{updated.merchant_reference} {updated.status}')
            except APIException:
                self.stderr.write(f'{attempt.merchant_reference} verification unavailable')
            finally:
                PaymentAttempt.objects.filter(pk=attempt.pk).update(updated_at=timezone.now())
