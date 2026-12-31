"""Check and approve paper operations sheets submitted as JSON.."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import (
    BurnerPeriod, Check, Crew, Engine, EngineRun, LogEntry, MeterReading, OperatingDay, SheetDraft,
)

KEYS = {
    "date", "end_date", "day_number", "kind", "description", "form_version", "inspected_by",
    "prestart_checks", "operating_checks", "shutdown_checks", "readings", "engine_runs", "burner",
    "log", "treatment_70ml", "treatment_1000ml", "issues", "comments", "crew", "unclear",
}
STAGES = MeterReading.Stage.values
# The last reading of the day has one of these stages.
END_STAGES = ["pre_blowdown", "post_blowdown", "stop"]

# The feed meter is often read a few litres low the next morning.
TOLERANCE = Decimal("0.02")


def first_and_last(readings):
    """Start and final values from {stage: value}."""
    ends = [readings[s] for s in STAGES if s in END_STAGES and readings.get(s) is not None]
    return readings.get("start"), ends[-1] if ends else None


def plain(value):
    """303812.8000 as 303812.8"""
    return f"{value:f}".rstrip("0").rstrip(".") if "." in f"{value:f}" else f"{value:f}"


def stored_readings(day):
    result = {}
    for r in day.readings.all():
        result.setdefault(r.meter, {})[r.stage] = r.value
    return result


class Reader:
    """Turns a payload into typed values, collecting errors rather than stopping at the first."""

    def __init__(self, payload):
        self.errors, self.warnings = [], []
        if not isinstance(payload, dict):
            raise ValidationError("The sheet must be a JSON object.")
        self.p = payload
        for key in sorted(set(payload) - KEYS):
            self.errors.append(f"Unknown field: {key}")
        self.date = self.get_date("date")
        self.end_date = self.get_date("end_date")
        if self.date is None:
            self.errors.append("The date is missing.")
        elif self.date > timezone.localdate():
            self.errors.append("The date is in the future.")
        if self.date and self.end_date and self.end_date <= self.date:
            self.errors.append("The end date must be after the date.")
        self.number = self.whole("day_number")
        self.doses = {k: self.whole(k) for k in ("treatment_70ml", "treatment_1000ml")}
        self.kind = payload.get("kind") or ""
        if self.kind and self.kind not in OperatingDay.Kind.values:
            self.errors.append(f"Unknown kind: {self.kind}")
        self.issues = payload.get("issues")
        if self.issues not in (None, True, False):
            self.errors.append("issues must be true, false or empty.")
        self.readings = self.get_readings()
        self.engines = {e.name: e for e in Engine.objects.all()}
        self.runs = self.get_runs()
        self.burner = self.get_burner()
        self.log = self.get_log()
        self.checks = self.get_checks()
        self.crew = self.get_crew()

    def get_date(self, key):
        value = self.p.get(key)
        if not value:
            return None
        try:
            return date.fromisoformat(value)
        except (TypeError, ValueError):
            self.errors.append(f"{key} must look like 2026-10-24, not {value!r}")

    def whole(self, key):
        value = self.p.get(key)
        if value in (None, ""):
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 30000:
            self.errors.append(f"{key} must be a whole number, not {value!r}")
            return None
        return value

    def number_of(self, value, label, limit):
        if value in (None, ""):
            return None
        try:
            number = Decimal(str(value))
            if number.is_finite() and 0 <= number < limit:
                return number
        except InvalidOperation:
            pass
        self.errors.append(f"{label} is not a valid number: {value!r}")

    def rows(self, key):
        value = self.p.get(key) or []
        if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
            self.errors.append(f"{key} must be a list of objects.")
            return []
        return value

    def moment(self, value, label, day=None):
        """A time such as 12:25 or 1225 on the day of the sheet."""
        if value in (None, ""):
            return None
        text = str(value).replace(":", "").replace(".", "").zfill(4)
        try:
            on = date.fromisoformat(day) if day else self.date
            clock = time(int(text[:-2]), int(text[-2:]))
        except (TypeError, ValueError):
            self.errors.append(f"{label} is not a valid time: {value!r}")
            return None
        return timezone.make_aware(datetime.combine(on, clock)) if on else None

    def period(self, row, start_key, end_key, label):
        start = self.moment(row.get(start_key), label, row.get("date"))
        end = self.moment(row.get(end_key), label, row.get("date"))
        if start and end and end <= start:
            if timezone.localtime(start).hour >= 18 and timezone.localtime(end).hour < 6:
                end += timedelta(days=1)
            else:
                self.errors.append(f"{label} ends before it starts.")
        return start, end

    def get_readings(self):
        result = {}
        source = self.p.get("readings") or {}
        if not isinstance(source, dict) or not all(isinstance(v, dict) for v in source.values()):
            self.errors.append("readings must be an object for each meter.")
            return result
        for meter, stages in source.items():
            if meter not in MeterReading.Meter.values:
                self.errors.append(f"Unknown meter: {meter}")
                continue
            for stage in set(stages) - set(STAGES):
                self.errors.append(f"Unknown {meter} reading: {stage}")
            previous = None
            for stage in STAGES:
                value = self.number_of(stages.get(stage), f"{meter} {stage}", Decimal("1e8"))
                if value is None:
                    continue
                if previous is not None and value < previous:
                    self.errors.append(f"{meter} goes backwards at {stage}: {previous} to {value}")
                previous = value
                result.setdefault(meter, {})[stage] = value
        return result

    def get_runs(self):
        runs = []
        for row in self.rows("engine_runs"):
            engine = self.engines.get(row.get("engine"))
            label = f"The {row.get('engine')} run at {row.get('start')}"
            if not engine:
                self.errors.append(f"Unknown engine: {row.get('engine')}. Use one of: {', '.join(self.engines)}")
            kind = row.get("kind") or "run"
            if kind not in EngineRun.Kind.values:
                self.errors.append(f"{label} has an unknown kind: {kind}")
            start, end = self.period(row, "start", "end", label)
            if not start or not end:
                self.errors.append(f"{label} needs a start and an end.")
            elif engine:
                if any(e == engine and start < b and end > a for e, a, b, _ in runs):
                    self.errors.append(f"{label} overlaps another run of the same engine.")
                runs.append((engine, start, end, kind))
        return runs

    def get_burner(self):
        periods = []
        for i, row in enumerate(self.rows("burner"), 1):
            on, off = self.period(row, "on", "off", f"Burner period {i}")
            if not on:
                self.errors.append(f"Burner period {i} needs an on time.")
                continue
            if periods and (periods[-1][1] or periods[-1][0]) > on:
                self.warnings.append(f"Burner period {i} starts before period {i - 1} ends.")
            periods.append((on, off))
        return periods

    def get_log(self):
        return [
            {
                "time": self.moment(r.get("time"), "Log time", r.get("date")),
                "text": str(r.get("text") or ""),
                "boiler_psi": self.number_of(r.get("boiler_psi"), "Boiler psi", 1000),
                "line_psi": self.number_of(r.get("line_psi"), "Line psi", 1000),
            }
            for r in self.rows("log")
        ]

    def get_checks(self):
        checks = []
        for group in Check.Group.values:
            source = self.p.get(f"{group}_checks") or {}
            if not isinstance(source, dict):
                self.errors.append(f"{group}_checks must be an object.")
                continue
            checks += [(group, str(k)[:100], str(v or "")[:50]) for k, v in source.items()]
        return checks

    def get_crew(self):
        return [
            (str(r.get("role") or "")[:50], str(r["name"])[:100], bool(r.get("trainee")))
            for r in self.rows("crew") if r.get("name")
        ]

    def compare(self):
        """Warn about anything that does not fit the days around it."""
        warn = self.warnings.append
        unclear = self.p.get("unclear") or []
        for item in unclear if isinstance(unclear, list) else [unclear]:
            warn(f"Unclear on the scan: {item}")
        days = OperatingDay.objects.prefetch_related("readings")
        existing = days.filter(date=self.date).first()
        if existing:
            if existing.source == "paper":
                warn("A sheet for this date is already approved. Approving this one replaces it.")
            old = stored_readings(existing)
            for meter, stages in self.readings.items():
                for name, mine, theirs in zip(
                    ("start", "end"), first_and_last(stages), first_and_last(old.get(meter, {}))
                ):
                    # The spreadsheet has some values rounded.
                    if mine is not None and theirs is not None and abs(mine - theirs) > Decimal("0.011"):
                        warn(f"{meter} {name} is {plain(mine)}, but {existing.get_source_display()} has {plain(theirs)}")
        others = days.exclude(date=self.date)
        for meter, stages in self.readings.items():
            start, end = first_and_last(stages)
            if start is None or end is None:
                warn(f"{meter} has no {'start' if start is None else 'final'} reading.")
            before = others.filter(date__lt=self.date, readings__meter=meter).distinct().first()
            if before and start is not None:
                last = first_and_last(stored_readings(before)[meter])[1]
                if last is not None and start < last - TOLERANCE:
                    warn(f"{meter} starts at {start}, below {plain(last)} at the end of {before}.")
            after = others.filter(date__gt=self.date, readings__meter=meter).order_by("date").distinct().first()
            if after and end is not None:
                following = stored_readings(after)[meter].get("start")
                if following is not None and following < end - TOLERANCE:
                    warn(f"{meter} ends at {end}, above {plain(following)} at the start of {after}.")
            if start is not None and end is not None and self.kind in ("steam_up", "warm_up"):
                usual = []
                for d in others.filter(kind=self.kind, date__lt=self.date, readings__meter=meter).distinct()[:12]:
                    a, b = first_and_last(stored_readings(d)[meter])
                    if a is not None and b is not None:
                        usual.append(b - a)
                used = end - start
                if len(usual) >= 5 and not min(usual) * Decimal("0.8") <= used <= max(usual) * Decimal("1.2"):
                    warn(f"{meter} use of {used} is outside the usual {min(usual):.1f} to {max(usual):.1f}.")
        if self.number:
            if others.filter(number=self.number).exists():
                warn(f"Day {self.number} is already used by another date.")
            before = others.filter(date__lt=self.date, number__isnull=False).first()
            if before and self.number <= before.number:
                warn(f"Day {self.number} is not after day {before.number} on {before}.")
        for engine, start, end, _ in self.runs:
            if timezone.localtime(start).hour < 7:
                warn(f"{engine} starts before 07:00.")


def read_sheet(payload):
    """Return a Reader with .errors and .warnings filled in."""
    reader = Reader(payload)
    if reader.date and not reader.errors:
        reader.compare()
    return reader


def submit(payload):
    reader = read_sheet(payload)
    if reader.errors:
        raise ValidationError(reader.errors)
    return SheetDraft.objects.create(date=reader.date, payload=payload), reader.warnings


@transaction.atomic
def approve(draft, user=None):
    """Write a draft to the live tables, replacing what was held for that date."""
    draft = SheetDraft.objects.select_for_update(of=("self",)).get(pk=draft.pk)
    if draft.status == SheetDraft.Status.APPROVED:
        raise ValidationError("This sheet is already approved.")
    sheet = read_sheet(draft.payload)
    if sheet.errors:
        raise ValidationError(sheet.errors)
    p = draft.payload
    day = OperatingDay.objects.filter(date=sheet.date).first() or OperatingDay(date=sheet.date)
    day.source = OperatingDay.Source.PAPER
    day.end_date = sheet.end_date or day.end_date
    day.number = sheet.number
    day.kind = sheet.kind or day.kind
    day.description = p.get("description") or day.description
    day.form_version = p.get("form_version") or ""
    day.inspected_by = p.get("inspected_by") or ""
    day.treatment_70ml, day.treatment_1000ml = sheet.doses["treatment_70ml"], sheet.doses["treatment_1000ml"]
    day.issues = sheet.issues
    day.comments = p.get("comments") or ""
    day.full_clean()
    day.save()

    # Meters that are not on the paper form, such as electricity, keep their readings.
    day.readings.filter(meter__in=sheet.readings).delete()
    MeterReading.objects.bulk_create(
        MeterReading(day=day, meter=m, stage=s, value=v)
        for m, stages in sheet.readings.items() for s, v in stages.items()
    )
    for related in (day.engine_runs, day.burner_periods, day.log, day.checks, day.crew):
        related.all().delete()
    EngineRun.objects.bulk_create(
        EngineRun(day=day, engine=e, start=a, end=b, kind=k) for e, a, b, k in sheet.runs
    )
    BurnerPeriod.objects.bulk_create(BurnerPeriod(day=day, on=a, off=b) for a, b in sheet.burner)
    LogEntry.objects.bulk_create(LogEntry(day=day, **row) for row in sheet.log)
    Check.objects.bulk_create(Check(day=day, group=g, name=n, result=r) for g, n, r in sheet.checks)
    Crew.objects.bulk_create(Crew(day=day, role=r, name=n, trainee=t) for r, n, t in sheet.crew)

    draft.date = sheet.date
    draft.status = SheetDraft.Status.APPROVED
    draft.approved_at = timezone.now()
    draft.approved_by = user
    draft.save()
    return day
