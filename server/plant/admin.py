from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.html import format_html_join

from .models import Asset, Device, EventType, LogEntry, OperatingDay, Reading, Series, Sheet, Tariff
from .readings import in_window
from .sheets import approve, read_sheet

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


@admin.register(Sheet)
class SheetAdmin(admin.ModelAdmin):
    list_display = ["date", "status", "created_at", "approved_by"]
    list_filter = ["status"]
    readonly_fields = ["status", "to_check", "created_at", "approved_at", "approved_by"]
    fields = ["status", "to_check", "contents", "created_at", "approved_at", "approved_by"]
    actions = ["approve_sheets"]

    @admin.display(description="To check against the scan")
    def to_check(self, sheet):
        if sheet.pk is None or sheet.status == Sheet.Status.APPROVED:
            return "-"
        read = read_sheet(sheet.contents)
        found = [f"Must be fixed: {e}" for e in read.errors] + read.warnings
        return format_html_join("", "<div>{}</div>", ((line,) for line in found)) or "Nothing found"

    def has_add_permission(self, request):
        return False  # use `manage.py add_sheet`

    def has_change_permission(self, request, obj=None):
        approved = obj is not None and obj.status == Sheet.Status.APPROVED
        return not approved and super().has_change_permission(request, obj)

    def save_model(self, request, obj, form, change):
        obj.date = read_sheet(obj.contents).date or obj.date
        super().save_model(request, obj, form, change)

    @admin.action(description="Approve and add to the records", permissions=["change"])
    def approve_sheets(self, request, queryset):
        for sheet in queryset.order_by("date"):
            try:
                approve(sheet, request.user)
                self.message_user(request, f"Approved: {sheet}")
            except ValidationError as e:
                self.message_user(request, f"{sheet}: {' '.join(e.messages)}", messages.ERROR)
