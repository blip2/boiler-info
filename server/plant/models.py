import hashlib
import secrets

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Func, Q


class Device(models.Model):
    """Something that sends sensor readings, such as the boiler Pi."""

    name = models.CharField(max_length=50, unique=True)
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    last_seen = models.DateTimeField(null=True, blank=True, editable=False)

    def __str__(self):
        return self.name

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def new_token(self):
        """Set a new random token and return it. Only its hash is stored."""
        token = secrets.token_urlsafe(32)
        self.token_hash = self.hash_token(token)
        return token


class Telemetry(models.Model):
    """One reading. The I/O module is read less often than the meter, so columns may be empty."""

    pk = models.CompositePrimaryKey("device_id", "ts")
    device = models.ForeignKey(Device, on_delete=models.PROTECT, db_index=False)
    ts = models.DateTimeField(db_index=True)
    clock_ok = models.BooleanField(
        null=True, help_text="False if the device's clock was not synchronised. Empty if unknown."
    )

    running = models.BooleanField(null=True)
    lockout = models.BooleanField(null=True)
    feedpump = models.BooleanField(null=True)
    pressure = models.FloatField(null=True, help_text="bar")
    temp1 = models.FloatField(null=True, help_text="Shell, °C")
    temp2 = models.FloatField(null=True)
    temp3 = models.FloatField(null=True)
    i1 = models.FloatField(null=True)
    i2 = models.FloatField(null=True)
    i3 = models.FloatField(null=True)
    v1 = models.FloatField(null=True)
    v2 = models.FloatField(null=True)
    v3 = models.FloatField(null=True)
    v12 = models.FloatField(null=True)
    v23 = models.FloatField(null=True)
    v31 = models.FloatField(null=True)
    kw = models.FloatField(null=True)
    kw1 = models.FloatField(null=True)
    kw2 = models.FloatField(null=True)
    kw3 = models.FloatField(null=True)
    hz = models.FloatField(null=True)
    kwh = models.FloatField(null=True, help_text="Meter total")
    # No longer sent. Kept for history.
    steam = models.FloatField(null=True, help_text="kg/h, November 2025 metering")
    water = models.FloatField(null=True)
    damper = models.FloatField(null=True)

    class Meta:
        verbose_name_plural = "telemetry"


class Tariff(models.Model):
    """Unit rates for one fuel over a range of dates. Costs use the rate in force on the day."""

    class Fuel(models.TextChoices):
        GAS = "gas", "Gas"
        ELECTRICITY = "electricity", "Electricity"

    fuel = models.CharField(max_length=20, choices=Fuel)
    valid_from = models.DateField()
    valid_to = models.DateField(
        null=True, blank=True, help_text="Last day this rate applies. Leave empty if still in force."
    )
    unit_rate = models.DecimalField("unit rate (p/kWh)", max_digits=8, decimal_places=4)
    night_rate = models.DecimalField(
        "night rate (p/kWh)", max_digits=8, decimal_places=4, null=True, blank=True,
        help_text="Electricity only. Leave empty if one rate applies all day.",
    )
    climate_levy = models.DecimalField(
        "climate change levy (p/kWh)", max_digits=8, decimal_places=4, default=0
    )
    standing_charge = models.DecimalField(
        "standing charge (p/day)", max_digits=10, decimal_places=4, default=0,
        help_text="All fixed charges, for reference. Not included in the cost of a steaming day.",
    )
    vat_percent = models.DecimalField("VAT (%)", max_digits=5, decimal_places=2, default=5)
    notes = models.CharField(max_length=300, blank=True, help_text="For example, the bill it came from.")

    class Meta:
        ordering = ["fuel", "-valid_from"]
        constraints = [
            models.CheckConstraint(
                condition=Q(valid_to__isnull=True) | Q(valid_to__gte=F("valid_from")),
                name="tariff_dates_in_order",
            ),
            ExclusionConstraint(
                name="tariff_no_overlap",
                expressions=[
                    (
                        Func(
                            "valid_from", "valid_to",
                            RangeBoundary(inclusive_lower=True, inclusive_upper=True),
                            function="DATERANGE",
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                    ("fuel", RangeOperators.EQUAL),
                ],
                violation_error_message="These dates overlap another tariff for the same fuel.",
            ),
        ]

    def clean(self):
        # Checked here, because Postgres raises an error when testing a backwards range for overlap.
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValidationError({"valid_to": "The last day must not be before the first day."})

    def __str__(self):
        return f"{self.get_fuel_display()} from {self.valid_from}"


class Engine(models.Model):
    name = models.CharField(max_length=50, unique=True)
    position = models.PositiveSmallIntegerField(default=0, help_text="Order on the paper form.")

    class Meta:
        ordering = ["position", "name"]

    def __str__(self):
        return self.name


class OperatingDay(models.Model):
    """One day of operation, from an approved paper sheet or the old spreadsheets."""

    class Kind(models.TextChoices):
        STEAM_UP = "steam_up", "Steam up"
        WARM_UP = "warm_up", "Warm up"
        HIRE = "hire", "Hire event"
        SPECIAL_EVENT = "special_event", "Special event"
        SPECIAL_RUN = "special_run", "Special run"
        OTHER = "other", "Other or not known"

    class Source(models.TextChoices):
        PAPER = "paper", "Paper sheet"
        SPREADSHEET = "spreadsheet", "Spreadsheet"
        WORKBOOK = "workbook", "Steam plant operation logs workbook"

    date = models.DateField(unique=True)
    end_date = models.DateField(null=True, blank=True, help_text="Only if one sheet covers several dates.")
    number = models.PositiveIntegerField("day of operation", null=True, blank=True)
    kind = models.CharField(max_length=20, choices=Kind, default=Kind.OTHER)
    description = models.CharField(max_length=200, blank=True)
    source = models.CharField(max_length=20, choices=Source)
    steam_start = models.TimeField(null=True, blank=True)
    steam_end = models.TimeField(null=True, blank=True)
    electricity_kwh = models.DecimalField(
        "electricity used (kWh)", max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Only if known more precisely than the readings, which were rounded to 10 kWh from October 2024.",
    )
    form_version = models.CharField(max_length=20, blank=True)
    inspected_by = models.CharField(max_length=100, blank=True)
    treatment_70ml = models.PositiveSmallIntegerField("70 ml doses", null=True, blank=True)
    treatment_1000ml = models.PositiveSmallIntegerField("1,000 ml doses", null=True, blank=True)
    issues = models.BooleanField("issues observed", null=True, blank=True)
    comments = models.TextField(blank=True)

    class Meta:
        ordering = ["-date"]

    def __str__(self):
        return f"{self.date:%d %b %Y}"


class MeterReading(models.Model):
    class Meter(models.TextChoices):
        GAS = "gas", "Gas (m³)"
        FEED = "feed", "Feed water (m³)"
        SOFTENED = "softened", "Softened water (m³)"
        ELECTRICITY = "electricity", "Electricity (kWh)"

    class Stage(models.TextChoices):
        # In the order they are taken.
        START = "start", "Start"
        LIGHT_UP = "light_up", "Light up"
        POST_CIRCULATING = "post_circulating", "Post-circulating"
        PRE_BLOWDOWN = "pre_blowdown", "Pre-blowdown"
        POST_BLOWDOWN = "post_blowdown", "Post-blowdown"
        STOP = "stop", "Stop"

    day = models.ForeignKey(OperatingDay, on_delete=models.CASCADE, related_name="readings")
    meter = models.CharField(max_length=20, choices=Meter)
    stage = models.CharField(max_length=20, choices=Stage)
    value = models.DecimalField(max_digits=12, decimal_places=4)
    original_value = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True, help_text="What was recorded, if corrected."
    )
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["day", "meter", "stage"], name="one_reading_per_stage")
        ]

    def __str__(self):
        return f"{self.get_meter_display()} {self.get_stage_display()}"


class EngineRun(models.Model):
    class Kind(models.TextChoices):
        RUN = "run", "Run"
        TEST = "test", "Test"

    day = models.ForeignKey(OperatingDay, on_delete=models.CASCADE, related_name="engine_runs")
    engine = models.ForeignKey(Engine, on_delete=models.PROTECT)
    start = models.DateTimeField()
    end = models.DateTimeField()
    kind = models.CharField(max_length=10, choices=Kind, default=Kind.RUN)

    class Meta:
        ordering = ["start"]
        constraints = [models.CheckConstraint(condition=Q(end__gt=F("start")), name="engine_run_in_order")]


class BurnerPeriod(models.Model):
    """Burner on and off times written on the sheet, usually for a warm-up."""

    day = models.ForeignKey(OperatingDay, on_delete=models.CASCADE, related_name="burner_periods")
    on = models.DateTimeField()
    off = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["on"]


class LogEntry(models.Model):
    day = models.ForeignKey(OperatingDay, on_delete=models.CASCADE, related_name="log")
    time = models.DateTimeField(null=True, blank=True)
    text = models.TextField(blank=True)
    boiler_psi = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    line_psi = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)

    class Meta:
        ordering = ["pk"]
        verbose_name_plural = "log"


class Check(models.Model):
    class Group(models.TextChoices):
        PRESTART = "prestart", "Prestart"
        OPERATING = "operating", "Operating"
        SHUTDOWN = "shutdown", "Shutdown"

    day = models.ForeignKey(OperatingDay, on_delete=models.CASCADE, related_name="checks")
    group = models.CharField(max_length=10, choices=Group)
    name = models.CharField(max_length=100)
    result = models.CharField(max_length=50, blank=True, help_text="As written. Empty if the box is blank.")

    class Meta:
        ordering = ["pk"]


class Crew(models.Model):
    day = models.ForeignKey(OperatingDay, on_delete=models.CASCADE, related_name="crew")
    role = models.CharField(max_length=50)
    name = models.CharField(max_length=100)
    trainee = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = "crew"


class HistoricDay(models.Model):
    """Daily totals for the boilers used before December 2023."""

    date = models.DateField()
    boiler = models.CharField(max_length=50)
    hours = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    gas_m3 = models.DecimalField("gas (m³)", max_digits=10, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-date"]
        constraints = [models.UniqueConstraint(fields=["date", "boiler"], name="one_historic_day")]


class SheetDraft(models.Model):
    """A paper sheet as read from its scan. It reaches the live tables only when a person approves it."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Waiting for approval"
        APPROVED = "approved", "Approved"

    date = models.DateField(editable=False)
    payload = models.JSONField("contents")
    status = models.CharField(max_length=10, choices=Status, default=Status.DRAFT, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True, editable=False)
    approved_by = models.ForeignKey(
        "auth.User", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"Sheet for {self.date:%d %b %Y}"
