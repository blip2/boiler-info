from django.core.management.base import BaseCommand

from plant.models import Device


class Command(BaseCommand):
    help = "Create a device, or replace its token. The token is shown once."

    def add_arguments(self, parser):
        parser.add_argument("name")

    def handle(self, name, **options):
        device = Device.objects.filter(name=name).first() or Device(name=name)
        token = device.new_token()
        device.save()
        self.stdout.write(token)
