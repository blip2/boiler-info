from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from plant.readings import thin_all, tidy, vacuum


class Command(BaseCommand):
    help = "Reduce readings older than FULL_DETAIL_DAYS to their changes, and keep the table quick to read."

    def handle(self, **options):
        removed = thin_all(timezone.now() - timedelta(days=settings.FULL_DETAIL_DAYS))
        vacuum()
        self.stdout.write(f"Removed {removed} readings that repeated the one before.")
        for table in tidy():
            self.stdout.write(f"Rewrote {table}.")
