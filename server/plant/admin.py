from django.contrib import admin
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html_join

from .models import Asset, Device, EventType, LogEntry, OperatingDay, Reading, Scan, Series, Sheet, Tariff
from .readings import in_window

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


@admin.register(Asset)
class AssetAdmin(admin.ModelAdmin):
    list_display = ["name", "type"]
    list_filter = ["type"]


@admin.register(Series)
class SeriesAdmin(admin.ModelAdmin):
    list_display = ["asset", "name", "unit", "kind", "pi_field", "tolerance", "max_gap", "public"]
    list_display_links = ["name"]
    list_filter = ["kind", "asset__type"]
    list_select_related = ["asset"]


@admin.register(EventType)
class EventTypeAdmin(admin.ModelAdmin):
    list_display = ["name", "position"]
    list_editable = ["position"]


def lines(rows):
    return format_html_join("", "<div>{} &nbsp; {}</div>", rows) or "-"


@admin.register(OperatingDay)
class OperatingDayAdmin(admin.ModelAdmin):
    list_display = ["date", "number", "event_type", "title"]
    list_filter = ["event_type"]
    list_select_related = ["event_type"]
    date_hierarchy = "date"
    search_fields = ["title"]
    readonly_fields = ["readings", "log"]

    @admin.display(description="Readings not sent by the Pi")
    def readings(self, day):
        if day.pk is None:
            return "-"
        found = Reading.objects.filter(in_window(day.date, day.end_date), series__pi_field=None)
        return lines(
            (f"{timezone.localtime(r.ts):%H:%M}", f"{r.series}: {r.value:.10g} {r.series.unit}"
             + (f" ({r.get_quality_display().lower()})" if r.quality else ""))
            for r in found.select_related("series__asset").order_by("ts", "series_id")
        )

    def log(self, day):
        if day.pk is None:
            return "-"
        found = LogEntry.objects.filter(in_window(day.date, day.end_date))
        return lines((f"{timezone.localtime(e.ts):%H:%M}", e.text) for e in found)


@admin.register(LogEntry)
class LogEntryAdmin(admin.ModelAdmin):
    list_display = ["ts", "text"]
    date_hierarchy = "ts"
    search_fields = ["text"]


class ReadOnlyAdmin(admin.ModelAdmin):
    """For looking things up. Scans and sheets are changed on their own pages, under /ops/."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Sheet)
class SheetAdmin(ReadOnlyAdmin):
    list_display = ["date", "status", "scan", "created_at", "approved_by"]
    list_filter = ["status"]
    date_hierarchy = "date"

    def view_on_site(self, obj):
        return reverse("sheet", args=[obj.pk])


@admin.register(Scan)
class ScanAdmin(ReadOnlyAdmin):
    list_display = ["name", "page_count", "uploaded_at", "uploaded_by"]
    exclude = ["file"]

    def view_on_site(self, obj):
        return reverse("scan", args=[obj.pk])
