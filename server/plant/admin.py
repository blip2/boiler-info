from django.contrib import admin

from .models import Device, Tariff

admin.site.site_header = admin.site.site_title = "LMWS boiler data"


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = ["name", "last_seen"]
    readonly_fields = ["last_seen"]

    def has_add_permission(self, request):
        return False  # use `manage.py device_token`, which shows the token once


@admin.register(Tariff)
class TariffAdmin(admin.ModelAdmin):
    list_display = [
        "fuel", "valid_from", "valid_to", "unit_rate", "night_rate", "climate_levy", "vat_percent", "notes",
    ]
    list_filter = ["fuel"]
