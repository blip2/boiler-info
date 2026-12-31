import json
import sys

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from plant.sheets import submit


class Command(BaseCommand):
    help = "Add a paper sheet, as JSON, for a person to approve in the admin site."

    def add_arguments(self, parser):
        parser.add_argument("file", help="A JSON file, or - to read standard input")

    def handle(self, file, **options):
        try:
            if file == "-":
                payload = json.load(sys.stdin)
            else:
                with open(file) as f:
                    payload = json.load(f)
            draft, warnings = submit(payload)
        except ValidationError as e:
            raise CommandError("Not added:\n" + "\n".join(f"- {m}" for m in e.messages))
        except (OSError, ValueError) as e:
            raise CommandError(f"Can't read the sheet: {e}")
        for w in warnings:
            self.stdout.write(f"Check: {w}")
        self.stdout.write(f"Added: {draft}. Approve it at /ops/admin/plant/sheetdraft/{draft.pk}/change/")
