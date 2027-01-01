from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Everything that runs once a day. Started by Ofelia, from the labels in docker-compose.yml."

    def handle(self, **options):
        call_command("thin_readings", stdout=self.stdout)
        call_command("clearsessions")
        call_command("cleartokens", stdout=self.stdout)
        call_command("build_analysis", stdout=self.stdout, stderr=self.stderr)  # last, as it relies on another site
