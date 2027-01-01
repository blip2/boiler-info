"""Check and approve paper operations sheets submitted as JSON."""

from datetime import date, datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from .models import Asset, EventType, LogEntry, OperatingDay, Reading, Series, Sheet
from .readings import in_window, store, window

KEYS = {
    "date", "end_date", "day_number", "event_type", "title", "form_version", "readings", "engine_runs",
    "log", "treatment_70ml", "treatment_1000ml", "comments", "unclear",
}
METERS = {"gas": "Gas meter", "feed": "Feed water meter", "softened": "Softened water meter"}
# In the order they are taken.
STAGES = ["start", "post_circulating", "pre_blowdown", "post_blowdown", "stop"]
# Used before December 2023, and never on a sheet.
OLD_BOILERS = ["Lancashire boiler", "Stone Vapor boiler"]
SHEETS_BEGAN = date(2023, 12, 1)
GAUGES = {"boiler_psi": "Beel boiler", "line_psi": "Steam main"}

# The feed meter is often read a few litres low the next morning.
TOLERANCE = 0.02


def first_and_last(readings):
    """Start and final values from {stage: value}."""
    ends = [readings[s] for s in STAGES[1:] if s in readings]
    return readings.get("start"), ends[-1] if ends else None


def meter(name):
    return Series.objects.get(asset__name=METERS[name], key="volume")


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
        doses = [(self.whole(f"treatment_{ml}ml"), ml) for ml in (70, 1000)]
        self.treatment = None if all(n is None for n, _ in doses) else sum((n or 0) * ml for n, ml in doses)
        self.event_type = None
        if name := payload.get("event_type"):
            self.event_type = EventType.objects.filter(name__iexact=str(name)).first()
            if not self.event_type:
                known = ", ".join(EventType.objects.values_list("name", flat=True))
                self.errors.append(f"Unknown event type: {name}. Use one of: {known}")
        self.readings = self.get_readings()
        self.engines = {a.name: a for a in Asset.objects.filter(type="engine")}
        self.runs = self.get_runs()
        self.log = self.get_log()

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
            number = float(value)
            if not isinstance(value, bool) and 0 <= number < limit:
                return number
        except (TypeError, ValueError):
            pass
        self.errors.append(f"{label} is not a valid number: {value!r}")

    def rows(self, key):
        value = self.p.get(key) or []
        if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
            self.errors.append(f"{key} must be a list of objects.")
            return []
        return value

    def moment(self, value, label, day=None):
        """A time such as 12:25 or 1225 on the day of the sheet. Before 04:00 means after midnight."""
        if value in (None, ""):
            return None
        text = str(value).replace(":", "").replace(".", "").zfill(4)
        try:
            on = date.fromisoformat(day) if day else self.date
            clock = time(int(text[:-2]), int(text[-2:]))
        except (TypeError, ValueError):
            self.errors.append(f"{label} is not a valid time: {value!r}")
            return None
        if not on or not self.date:
            return None
        ts = timezone.make_aware(datetime.combine(on + timedelta(days=clock.hour < 4), clock))
        opens, closes = window(self.date, self.end_date)
        if not opens <= ts < closes:
            self.errors.append(f"{label} is not on the date of the sheet: {day}")
            return None
        return ts

    def period(self, row, start_key, end_key, label):
        start = self.moment(row.get(start_key), label, row.get("date"))
        end = self.moment(row.get(end_key), label, row.get("date"))
        if start and end:
            overnight = timezone.localdate(end) > timezone.localdate(start)
            if end <= start or (overnight and timezone.localtime(start).hour < 18):
                self.errors.append(f"{label} ends before it starts.")
        return start, end

    def get_readings(self):
        result = {}
        source = self.p.get("readings") or {}
        if not isinstance(source, dict) or not all(isinstance(v, dict) for v in source.values()):
            self.errors.append("readings must be an object for each meter.")
            return result
        for name, stages in source.items():
            if name not in METERS:
                self.errors.append(f"Unknown meter: {name}")
                continue
            for stage in set(stages) - set(STAGES):
                self.errors.append(f"Unknown {name} reading: {stage}")
            previous = None
            for stage in STAGES:
                value = self.number_of(stages.get(stage), f"{name} {stage}", 1e8)
                if value is None:
                    continue
                if previous is not None and value < previous:
                    self.errors.append(f"{name} goes backwards at {stage}: {previous} to {value}")
                previous = value
                result.setdefault(name, {})[stage] = value
        return result

    def get_runs(self):
        runs = []
        for row in self.rows("engine_runs"):
            engine = self.engines.get(row.get("engine"))
            label = f"The {row.get('engine')} run at {row.get('start')}"
            if not engine:
                self.errors.append(f"Unknown engine: {row.get('engine')}. Use one of: {', '.join(self.engines)}")
            kind = row.get("kind") or "run"
            if kind not in ("run", "test"):
                self.errors.append(f"{label} has an unknown kind: {kind}")
            start, end = self.period(row, "start", "end", label)
            if not start or not end:
                self.errors.append(f"{label} needs a start and an end.")
            elif engine:
                if any(e == engine and start < b and end > a for e, a, b, _ in runs):
                    self.errors.append(f"{label} overlaps another run of the same engine.")
                runs.append((engine, start, end, kind))
        return runs

    def get_log(self):
        """Lines with no time of their own take the time of the line above."""
        log, last = [], None
        for r in self.rows("log"):
            ts = self.moment(r.get("time"), "Log time", r.get("date"))
            last = ts or last
            log.append({
                "ts": last,
                "timed": ts is not None,
                "text": str(r.get("text") or "").strip(),
                **{k: self.number_of(r.get(k), k, 1000) for k in GAUGES},
            })
        return log

    def times(self):
        """When the first and last meter readings were probably taken. The sheet does not say."""
        moments = [r["ts"] for r in self.log if r["ts"]] + [t for _, a, b, _ in self.runs for t in (a, b)]

        def at(day, clock):
            return timezone.make_aware(datetime.combine(day, clock))

        start = min(moments, default=at(self.date, time(9)))
        end = max(moments, default=at(self.end_date or self.date, time(16, 30)))
        return start, max(end, start + timedelta(hours=1))

    def rows_to_store(self):
        """Everything on the sheet with a number, as rows for store()."""
        measured, estimated = Reading.Quality.MEASURED, Reading.Quality.TIME_ESTIMATED
        start, end = self.times()
        rows = {}

        def add(series, ts, value, quality):
            rows[series.pk, ts] = (series.pk, ts, float(value), quality)

        for name, stages in self.readings.items():
            series = meter(name)
            last_stage = [s for s in STAGES if s in stages][-1]
            for stage, value in stages.items():
                ts = {
                    "start": start,
                    "post_circulating": end if last_stage == stage else start + timedelta(minutes=30),
                    "post_blowdown": end + timedelta(minutes=15),
                }.get(stage, end)
                add(series, ts, value, estimated)
            if name == "feed" and "start" in stages and "post_circulating" in stages:
                circulated = Series.objects.get(asset=series.asset, key="circulated")
                add(circulated, end, round(stages["post_circulating"] - stages["start"], 4), estimated)
        if self.treatment is not None:
            add(Series.objects.get(asset__name="Water treatment", key="dose"), end, self.treatment, estimated)
        # Offs before ons, so that a run which follows straight on keeps its start.
        for value in (0, 1):
            for engine, a, b, _ in self.runs:
                add(running(engine), a if value else b, value, measured)
        for key, asset in GAUGES.items():
            gauge = Series.objects.get(asset__name=asset, key="gauge_pressure")
            for line in self.log:
                if line["timed"] and line[key] is not None:
                    add(gauge, line["ts"], line[key], measured)
        return list(rows.values())

    def log_to_store(self):
        start, end = self.times()
        lines = [(r["ts"] or start, r["text"]) for r in self.log if r["text"]]
        lines += [(a, f"{engine}: test run") for engine, a, _, kind in self.runs if kind == "test"]
        if comments := str(self.p.get("comments") or "").strip():
            lines.append((end, comments))
        return lines

    def compare(self):
        """Warn about anything that does not fit the days around it."""
        warn = self.warnings.append
        unclear = self.p.get("unclear") or []
        for item in unclear if isinstance(unclear, list) else [unclear]:
            warn(f"Unclear on the scan: {item}")
        if Sheet.objects.filter(date=self.date, status=Sheet.Status.APPROVED).exists():
            warn("A sheet for this date is already approved. Approving this one replaces it.")
        opens, closes = window(self.date, self.end_date)
        for name, stages in self.readings.items():
            start, end = first_and_last(stages)
            readings = Reading.objects.filter(series=meter(name)).order_by("ts")
            held = list(readings.filter(ts__gte=opens, ts__lt=closes).values_list("value", flat=True))
            if len(held) > 1:
                for label, mine, theirs in (("start", start, held[0]), ("end", end, held[-1])):
                    # The spreadsheet has some values rounded.
                    if mine is not None and abs(mine - theirs) > 0.011:
                        warn(f"{name} {label} is {mine:.10g}, but {theirs:.10g} is already recorded.")
            if start is None or end is None:
                warn(f"{name} has no {'start' if start is None else 'final'} reading.")
            before = readings.filter(ts__lt=opens).last()
            if before and start is not None and start < before.value - TOLERANCE:
                warn(f"{name} starts at {start:.10g}, below {before.value:.10g} on {day_of(before)}.")
            after = readings.filter(ts__gte=closes).first()
            if after and end is not None and after.value < end - TOLERANCE:
                warn(f"{name} ends at {end:.10g}, above {after.value:.10g} on {day_of(after)}.")
            if start is not None and end is not None and self.event_type:
                usual, used = self.usual(name), end - start
                if len(usual) >= 5 and not min(usual) * 0.8 <= used <= max(usual) * 1.2:
                    warn(f"{name} use of {used:.1f} is outside the usual {min(usual):.1f} to {max(usual):.1f}.")
        if self.number:
            others = OperatingDay.objects.exclude(date=self.date).filter(number__isnull=False)
            if others.filter(number=self.number).exists():
                warn(f"Day {self.number} is already used by another date.")
            before = others.filter(date__lt=self.date).first()
            if before and self.number <= before.number:
                warn(f"Day {self.number} is not after day {before.number} on {before}.")
        for engine, start, _, _ in self.runs:
            if timezone.localtime(start).hour < 7:
                warn(f"{engine} starts before 07:00.")

    def usual(self, name):
        """Use on the last dozen days of the same type."""
        with connection.cursor() as c:
            c.execute(
                "SELECT m.used FROM (SELECT day_id FROM public_data.operating_day WHERE event_type = %s AND date < %s"
                " ORDER BY date DESC LIMIT 12) d JOIN public_data.daily_meter m USING (day_id)"
                " WHERE m.asset = %s AND m.key = 'volume' AND m.used IS NOT NULL",
                [self.event_type.name, self.date, METERS[name]],
            )
            return [row[0] for row in c.fetchall()]


def day_of(reading):
    return f"{timezone.localtime(reading.ts):%d %b %Y}"


def running(engine):
    """The on/off series of an engine. A new engine gets one when it is first used."""
    return Series.objects.get_or_create(
        asset=engine, key="running", defaults={"name": "Running", "kind": Series.Kind.STATE}
    )[0]


def read_sheet(contents):
    """Return a Reader with .errors and .warnings filled in."""
    reader = Reader(contents)
    if reader.date and not reader.errors:
        reader.compare()
    return reader


@transaction.atomic
def submit(contents, scan=None, pages=(), old=None):
    """Add a draft, or correct an `old` one. Returns it with anything to check against the scan."""
    reader = read_sheet(contents)
    if pages and not (
        scan and isinstance(pages, list) and all(type(p) is int and 1 <= p <= scan.page_count for p in pages)
    ):
        reader.errors.append("The pages are not in the scan.")
    waiting = Sheet.objects.filter(date=reader.date, status=Sheet.Status.DRAFT)
    if reader.date and waiting.exclude(pk=old and old.pk).exists():
        reader.errors.append("There is already a draft for this date. Correct or discard that one.")
    if reader.errors:
        raise ValidationError(reader.errors)
    sheet = old or Sheet()
    sheet.date, sheet.contents = reader.date, contents
    if scan or not old:
        sheet.scan, sheet.pages = scan, sorted(set(pages))
    sheet.save()
    return sheet, reader.warnings


def previous_readings(day):
    """The nearest readings of each meter on either side of a day."""
    opens, closes = window(day)
    result = {}
    for name in METERS:
        readings = Reading.objects.filter(series=meter(name)).order_by("ts")
        before, after = readings.filter(ts__lt=opens).last(), readings.filter(ts__gte=closes).first()
        result[name] = {
            label: r and {"date": timezone.localdate(r.ts), "value": r.value}
            for label, r in (("before", before), ("after", after))
        }
    last = OperatingDay.objects.filter(date__lt=day, number__isnull=False).first()
    result["last_day_number"] = last and {"date": last.date, "number": last.number}
    return result


GUIDE = """Submit one JSON object for each operating day (usually the front and back of one sheet):

{
  "date": "2026-10-24", "end_date": null, "day_number": 131, "event_type": "Steam up",
  "title": "", "form_version": "V1.7",
  "readings": {
    "gas": {"start": 303286.8, "stop": 303812.8},
    "feed": {"start": 3966.632, "post_circulating": null, "pre_blowdown": 3972.959, "post_blowdown": 3973.586},
    "softened": {"start": 465.068, "pre_blowdown": 469.776, "post_blowdown": 470.377}
  },
  "engine_runs": [{"engine": "Bull", "start": "14:00", "end": "14:30", "kind": "run"}],
  "log": [
    {"time": "09:20", "text": "Burner on"},
    {"time": "09:50", "text": "Crown opened full", "boiler_psi": 100, "line_psi": 38}
  ],
  "treatment_70ml": 3, "treatment_1000ml": null, "comments": "",
  "unclear": ["Third digit of feed start: 6 or 0"]
}

- Only date is required. Leave out anything that is blank on the sheet; never fill a gap with a guess.
- Readings: copy every digit, using the decimal point printed on the form (3 places for water, 1 for gas).
- Engine runs: the shaded grid at the bottom of the front page. The hour is written above the first of its two boxes, and
  each box is 30 minutes, but shading often starts or stops part way through a box: give times to the nearest 5 minutes.
  The page is often photographed at an angle, so follow the ruled lines from the engine's name to its row. A gap is a
  new run. Use kind "test" where a test run is noted.
- "Hall engines" are Waddon, Triple, Easton & Amos and Dancers End. Older forms have no grid, so take runs from the log.
- "Makeup water" on older forms is the softened water meter.
- Log: one entry for each event, splitting lines that hold several. "All stop" is a log entry. Write burner on and off
  times as entries too. Put pressure on the boiler in boiler_psi and on the line in line_psi.
- treatment_70ml and treatment_1000ml are the tally marks. A blank box is null.
- A sheet that covers two dates: give end_date, and add "date" to the log entries and engine runs of the second day.
- Sheets on plain paper have the same information in another order. Put what doesn't fit in comments.
- Leave out the checks, crew, inspector's name and signature, and names in the comments.
- unclear: everything doubtful, in a few words, for the person who approves it.
"""


def days_without_sheets():
    """Past days that have no sheet, not even a draft, newest first.

    These are the operating days in the records, and any other day when the Pi saw the burner running.
    Days of the older boilers are left out, because they never had sheets.
    """
    with connection.cursor() as c:
        c.execute("""
            SELECT ((ts - interval '4 hours') AT TIME ZONE 'Europe/London')::date, sum(seconds) / 3600
            FROM public_data.state WHERE asset = 'Beel boiler' AND key = 'burner' AND "on" GROUP BY 1
        """)
        burner = dict(c.fetchall())
    recorded = {d.date: d for d in OperatingDay.objects.filter(date__gte=SHEETS_BEGAN).select_related("event_type")}
    spans = {d.date: d.end_date or d.date for d in recorded.values()}
    sheets = {}
    for sheet in Sheet.objects.all():
        end = spans.get(sheet.date, sheet.date)
        if sheet.status == Sheet.Status.DRAFT:  # its end date is not in the records yet
            try:
                end = max(end, date.fromisoformat(sheet.contents["end_date"]))
            except (KeyError, TypeError, ValueError):
                pass
        sheets[sheet.date] = max(end, sheets.get(sheet.date, end))

    def within(day, ranges):
        return any(first <= day <= last for first, last in ranges.items())

    today = (timezone.localtime() - timedelta(hours=4)).date()  # may still be running
    days = set(recorded) | {day for day in burner if not within(day, spans)}
    return [
        {
            "date": day, "end_date": spans.get(day, day), "record": recorded.get(day),
            "burner": sum(h for d, h in burner.items() if day <= d <= spans.get(day, day)),
        }
        for day in sorted(days, reverse=True) if spans.get(day, day) < today and not within(day, sheets)
    ]


def form_guide():
    engines = ", ".join(Asset.objects.filter(type="engine").values_list("name", flat=True))
    types = ", ".join(EventType.objects.values_list("name", flat=True))
    return f"{GUIDE}\nEngines: {engines}\nEvent types: {types}\n"


@transaction.atomic
def approve(sheet, user=None):
    """Add a sheet to the records, replacing what the same meters, engines and gauges had for that day."""
    sheet = Sheet.objects.select_for_update(of=("self",)).get(pk=sheet.pk)
    if sheet.status == Sheet.Status.APPROVED:
        raise ValidationError("This sheet is already approved.")
    reader = read_sheet(sheet.contents)
    if reader.errors:
        raise ValidationError(reader.errors)
    p = sheet.contents
    day = OperatingDay.objects.filter(date=reader.date).first() or OperatingDay(date=reader.date)
    day.end_date = reader.end_date or day.end_date
    day.number = reader.number or day.number
    day.event_type = reader.event_type or day.event_type
    day.title = p.get("title") or day.title
    day.full_clean()
    day.save()

    # Series that the Pi sends, and meters that this sheet leaves out, keep their readings.
    keep = OLD_BOILERS + [asset for name, asset in METERS.items() if name not in reader.readings]
    if reader.treatment is None:
        keep.append("Water treatment")
    replaced = Series.objects.filter(pi_field=None).exclude(asset__name__in=keep)
    Reading.objects.filter(in_window(day.date, day.end_date), series__in=replaced).delete()
    store(reader.rows_to_store())
    LogEntry.objects.filter(sheet__date=reader.date).delete()
    LogEntry.objects.bulk_create(LogEntry(ts=ts, text=text, sheet=sheet) for ts, text in reader.log_to_store())

    sheet.date = reader.date
    sheet.status = Sheet.Status.APPROVED
    sheet.approved_at = timezone.now()
    sheet.approved_by = user
    sheet.save()
    return day
