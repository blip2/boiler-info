import csv
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from plant.models import Tariff


class Command(BaseCommand):
    help = "Add tariffs from data/tariffs.csv. Tariffs already entered are left alone."

    def add_arguments(self, parser):
        parser.add_argument("--file", type=Path, default=settings.BASE_DIR / "data/tariffs.csv")

    @transaction.atomic
    def handle(self, file, **options):
        with file.open(newline="") as f:
            for row in csv.DictReader(f):
                row["valid_to"] = row["valid_to"] or None
                row["night_rate"] = row["night_rate"] or None
                if Tariff.objects.filter(fuel=row["fuel"], valid_from=row["valid_from"]).exists():
                    self.stdout.write(f"Already there: {row['fuel']} from {row['valid_from']}")
                    continue
                tariff = Tariff(**row)
                tariff.full_clean()
                tariff.save()
                self.stdout.write(f"Added: {tariff}")
