from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.utils.html import format_html_join

from .models import (
    BurnerPeriod, Check, Crew, Device, Engine, EngineRun, HistoricDay, LogEntry, MeterReading, OperatingDay,
    SheetDraft, Tariff,
)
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


def inline(model):
    return type(f"{model.__name__}Inline", (admin.TabularInline,), {"model": model, "extra": 0})


@admin.register(OperatingDay)
class OperatingDayAdmin(admin.ModelAdmin):
    list_display = ["date", "number", "kind", "description", "source"]
    list_filter = ["kind", "source"]
    date_hierarchy = "date"
    search_fields = ["description", "comments"]
    inlines = [inline(m) for m in (MeterReading, EngineRun, BurnerPeriod, LogEntry, Check, Crew)]


@admin.register(SheetDraft)
class SheetDraftAdmin(admin.ModelAdmin):
    list_display = ["date", "status", "created_at", "approved_by"]
    list_filter = ["status"]
    readonly_fields = ["status", "to_check", "created_at", "approved_at", "approved_by"]
    fields = ["status", "to_check", "payload", "created_at", "approved_at", "approved_by"]
    actions = ["approve_sheets"]

    @admin.display(description="To check against the scan")
    def to_check(self, draft):
        if draft.pk is None or draft.status == SheetDraft.Status.APPROVED:
            return "-"
        sheet = read_sheet(draft.payload)
        lines = [f"Must be fixed: {e}" for e in sheet.errors] + sheet.warnings
        return format_html_join("", "<div>{}</div>", ((line,) for line in lines)) or "Nothing found"

    def has_add_permission(self, request):
        return False  # use `manage.py add_sheet`

    def has_change_permission(self, request, obj=None):
        approved = obj is not None and obj.status == SheetDraft.Status.APPROVED
        return not approved and super().has_change_permission(request, obj)

    def save_model(self, request, obj, form, change):
        obj.date = read_sheet(obj.payload).date or obj.date
        super().save_model(request, obj, form, change)

    @admin.action(description="Approve and add to the records", permissions=["change"])
    def approve_sheets(self, request, queryset):
        for draft in queryset.order_by("date"):
            try:
                approve(draft, request.user)
                self.message_user(request, f"Approved: {draft}")
            except ValidationError as e:
                self.message_user(request, f"{draft}: {' '.join(e.messages)}", messages.ERROR)


@admin.register(HistoricDay)
class HistoricDayAdmin(admin.ModelAdmin):
    list_display = ["date", "boiler", "hours", "gas_m3"]
    list_filter = ["boiler"]


admin.site.register(Engine)
