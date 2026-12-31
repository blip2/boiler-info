import hashlib
import os
import secrets

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import ArrayField, RangeBoundary, RangeOperators
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Func, Q


def scan_path(scan, filename):
    # The name given by the uploader is kept in Scan.name, and never used as a path.
    return f"scans/{secrets.token_hex(16)}{os.path.splitext(filename)[1].lower()}"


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


class Asset(models.Model):
    """Something that is measured: a boiler, an engine or a meter."""

    class Type(models.TextChoices):
        BOILER = "boiler", "Boiler"
        ENGINE = "engine", "Engine"
        METER = "meter", "Meter"
        OTHER = "other", "Other"

    name = models.CharField(max_length=50, unique=True)
    type = models.CharField(max_length=10, choices=Type, default=Type.OTHER)

    class Meta:
        ordering = ["type", "name"]

    def __str__(self):
        return self.name


class Series(models.Model):
    """One measured quantity of an asset. Its values are in Reading."""

    class Kind(models.TextChoices):
        GAUGE = "gauge", "Gauge: the value at a moment"
        COUNTER = "counter", "Counter: a running total, such as a meter"
        STATE = "state", "State: 1 is on, 0 is off"
        AMOUNT = "amount", "Amount: a quantity to add up, such as a dose or a stroke"

    id = models.SmallAutoField(primary_key=True)
    asset = models.ForeignKey(Asset, on_delete=models.PROTECT, related_name="series")
    key = models.SlugField(max_length=30)
    name = models.CharField(max_length=60)
    unit = models.CharField(max_length=10, blank=True)
    kind = models.CharField(max_length=10, choices=Kind)
    public = models.BooleanField(default=True, help_text="Anyone can see this on the dashboards.")
    pi_field = models.CharField(
        max_length=30, unique=True, null=True, blank=True, help_text="The name a device sends it under."
    )
    tolerance = models.FloatField(
        null=True, blank=True,
        help_text="After the full detail period, only changes larger than this are kept. Empty keeps everything.",
    )
    max_gap = models.PositiveIntegerField(
        "longest gap (seconds)", null=True, blank=True,
        help_text="One reading is always kept at least this often. A longer gap means the device was off.",
    )
    thinned_to = models.DateTimeField(null=True, editable=False)

    class Meta:
        ordering = ["asset", "key"]
        verbose_name_plural = "series"
        constraints = [
            models.UniqueConstraint(fields=["asset", "key"], name="one_series_per_key"),
            models.CheckConstraint(
                condition=Q(tolerance__isnull=True)
                | Q(tolerance__gte=0, max_gap__isnull=False) & ~Q(kind="amount"),
                name="thinning_needs_a_gap_and_no_amounts",
                violation_error_message="A tolerance needs a longest gap, and cannot be used for amounts.",
            ),
        ]

    def __str__(self):
        return f"{self.asset}: {self.name}"


class Reading(models.Model):
    """Every number, from any source. The table is partitioned by year in migration 0001."""

    class Quality(models.IntegerChoices):
        MEASURED = 0, "Measured"
        TIME_ESTIMATED = 1, "Time estimated"
        CORRECTED = 2, "Value corrected"

    pk = models.CompositePrimaryKey("series_id", "ts")
    ts = models.DateTimeField()
    value = models.FloatField()
    series = models.ForeignKey(Series, on_delete=models.PROTECT, db_index=False)
    quality = models.SmallIntegerField(choices=Quality, default=Quality.MEASURED)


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


class EventType(models.Model):
    name = models.CharField(max_length=50, unique=True)
    position = models.PositiveSmallIntegerField(default=0, help_text="Order in lists.")

    class Meta:
        ordering = ["position", "name"]

    def __str__(self):
        return self.name


class OperatingDay(models.Model):
    """What a day was for. Readings and log entries are matched to it by time."""

    date = models.DateField(unique=True)
    end_date = models.DateField(null=True, blank=True, help_text="Only if it covers several dates.")
    number = models.PositiveIntegerField("day of operation", null=True, blank=True)
    event_type = models.ForeignKey(
        EventType, on_delete=models.PROTECT, null=True, blank=True, help_text="Leave empty if not known."
    )
    title = models.CharField(max_length=200, blank=True, help_text="Private, because it can name a customer.")

    class Meta:
        ordering = ["-date"]

    def __str__(self):
        return f"{self.date:%d %b %Y}"


class Scan(models.Model):
    """An uploaded scan or photo of paper sheets. Often one file holds several days. Private."""

    name = models.CharField(max_length=200)
    file = models.FileField(upload_to=scan_path)
    page_count = models.PositiveSmallIntegerField()
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey("auth.User", on_delete=models.PROTECT)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return self.name

    def unread_pages(self):
        used = {p for sheet in self.sheets.all() for p in sheet.pages}
        return [p for p in range(1, self.page_count + 1) if p not in used]


class Sheet(models.Model):
    """A paper sheet as read from its scan. It reaches the records only when a person approves it."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Waiting for approval"
        APPROVED = "approved", "Approved"

    date = models.DateField(editable=False)
    contents = models.JSONField()
    scan = models.ForeignKey(Scan, on_delete=models.PROTECT, null=True, blank=True, related_name="sheets")
    pages = ArrayField(models.PositiveSmallIntegerField(), default=list, blank=True)
    status = models.CharField(max_length=10, choices=Status, default=Status.DRAFT, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(
        null=True, blank=True, editable=False, help_text="When a person last changed the draft."
    )
    approved_at = models.DateTimeField(null=True, blank=True, editable=False)
    approved_by = models.ForeignKey(
        "auth.User", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"Sheet for {self.date:%d %b %Y}"


class LogEntry(models.Model):
    """A note at a moment. Always private."""

    ts = models.DateTimeField("time", db_index=True)
    text = models.TextField()
    sheet = models.ForeignKey(Sheet, on_delete=models.CASCADE, null=True, blank=True, editable=False)

    class Meta:
        ordering = ["ts", "pk"]
        verbose_name_plural = "log entries"

    def __str__(self):
        return self.text[:60]
