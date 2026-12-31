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
