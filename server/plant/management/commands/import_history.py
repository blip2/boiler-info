import csv
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

import openpyxl
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from plant.models import EventType, LogEntry, OperatingDay, Reading, Series, Sheet
from plant.readings import in_window, store
from plant.sheets import OLD_BOILERS, TOLERANCE

# Columns of the Raw Data tab. Burner and pump figures are left out, because the Pi's data gives them.
METERS = {
    "Feed Reading": "feed", "Makeup Reading": "softened",
    "Gas (m3)": "gas", "Elec Reading (kWh)": "electricity",
}
SERIES = {
    "feed": ("Feed water meter", "volume"), "softened": ("Softened water meter", "volume"),
    "gas": ("Gas meter", "volume"), "electricity": ("Electricity meter", "energy"),
}
STAGES = {"Start": "start", "Light Up": "light_up", "End": "stop"}
TYPES = ["Steam Up", "Warm Up", "Hire Event", "Special Event", "Special Run"]
ESTIMATED, CORRECTED = Reading.Quality.TIME_ESTIMATED, Reading.Quality.CORRECTED


def number(value):
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        raise CommandError(f"Expected a number, not {value!r}")


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, (int, float)):
        return date(1899, 12, 30) + timedelta(days=int(value))


def as_time(value):
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, (int, float)):
        minutes = round(value * 1440)
        return time(minutes // 60, minutes % 60)
    return value if isinstance(value, time) else None


def guess_type(text):
    text = text.lower()
    if "steam up" in text:
        return "Steam Up"
    return "Warm Up" if "warm" in text else None


def moment(day, clock):
    return timezone.make_aware(datetime.combine(day, clock))


def rows(book, name, first_heading):
    """Rows below the heading row, as dictionaries."""
    if name not in book.sheetnames:
        raise CommandError(f"There is no {name!r} tab.")
    headings = None
    for row in book[name].iter_rows(values_only=True):
        if headings is None:
            if row and row[0] == first_heading:
                headings = row
        elif row and row[0] is not None:
            yield {h: v for h, v in zip(headings, row) if h}
    if headings is None:
        raise CommandError(f"Can't find the {first_heading!r} heading in the {name!r} tab.")


class Command(BaseCommand):
    help = (
        "Add days from the spreadsheet and the older logs workbook, both saved as .xlsx. "
        "Days already held are left alone, so this can be repeated."
    )

    def add_arguments(self, parser):
        parser.add_argument("spreadsheet", type=Path)
        parser.add_argument("--workbook", type=Path, help="Steam plant operation logs data.xlsx")

    def open(self, path):
        try:
            return openpyxl.load_workbook(path, data_only=True)
        except Exception as e:
            raise CommandError(f"Can't open {path}: {e}")

    @transaction.atomic
    def handle(self, spreadsheet, workbook, **options):
        self.fixes = defaultdict(list)
        with (settings.BASE_DIR / "data/corrections.csv").open(newline="") as f:
            for row in csv.DictReader(f):
                self.fixes[row["source"], row["date"]].append(row)

        book = self.open(spreadsheet)
        days = self.read_spreadsheet(book)
        if workbook:
            self.add_workbook(days, self.open(workbook))
        self.series = {k: Series.objects.get(asset__name=a, key=key) for k, (a, key) in SERIES.items()}
        self.types = {t: EventType.objects.get(name__iexact=t) for t in TYPES}
        added = 0
        held = {d.date: d for d in OperatingDay.objects.all()}
        for day in sorted(days.values(), key=lambda d: d["date"]):
            if day["date"] in held:
                self.compare(day, held[day["date"]])
            else:
                self.save(day)
                added += 1
        self.stdout.write(f"Added {added} days. {len(days) - added} were already there.")
        self.add_historic(book)
        self.report()

    def fix(self, source, day, field, value):
        """Return the corrected value, the original if it changed, and the reason."""
        for f in self.fixes[source, day.isoformat()]:
            if f["field"] != field:
                continue
            is_date = field == "date"
            old, new = (date.fromisoformat(f[k]) if is_date else number(f[k]) for k in ("old", "new"))
            if value == old:
                self.stdout.write(f"Corrected {source} {day} {field}: {f['old']} to {f['new']}")
                return new, old, f["reason"]
            self.stdout.write(f"Correction not needed: {source} {day} {field} is {value}")
        return value, None, ""

    def read_spreadsheet(self, book):
        days, current = {}, None
        for row in rows(book, "Raw Data", "Date"):
            on, stage = as_date(row["Date"]), STAGES.get(row["Reading"])
            if not on or not stage:
                raise CommandError(f"Unexpected row in Raw Data: {row['Date']} {row['Reading']}")
            if stage == "start":
                if on in days:
                    raise CommandError(f"{on} has two Start rows in Raw Data.")
                current = days[on] = {
                    "date": on, "end_date": None, "title": "", "type": None, "readings": {},
                }
                power_start = number(row["Elec Reading (kWh)"])
            elif current is None or on < current["date"] or (on - current["date"]).days > 2:
                raise CommandError(f"The {row['Reading']} row for {on} has no Start row.")
            elif on != current["date"]:
                current["end_date"] = on
            current["title"] = current["title"] or (row["Description"] or "").strip()
            if row["Type"]:
                if row["Type"] not in TYPES:
                    raise CommandError(f"Unknown type in Raw Data on {on}: {row['Type']}")
                current["type"] = row["Type"]
            if stage == "light_up":
                power_start = number(row["Elec Reading (kWh)"]) or power_start
            used = number(row.get("Elec Use (kWh)")) if stage == "stop" else None
            for column, meter in METERS.items():
                value = number(row[column])
                if value is not None:
                    current["readings"][meter, stage] = self.fix("spreadsheet", on, f"{meter} {stage}", value)
            # The use was typed in from the Pi's meter, so it is more precise than the rounded readings.
            if used and power_start is not None and not current["readings"].get(("electricity", "stop"), [0, 0])[1]:
                current["readings"]["electricity", "stop"] = round(power_start + used, 4), None, ""
        # Some early days are only described in the Usage tab, whose date column has no heading.
        if "Usage" in book.sheetnames:
            for row in book["Usage"].iter_rows(values_only=True, max_col=2):
                day = days.get(as_date(row[0])) if len(row) > 1 else None
                if day and not day["title"] and row[1]:
                    day["title"] = row[1].strip()
        for day in days.values():
            day["type"] = day["type"] or guess_type(day["title"])
        return days

    def add_workbook(self, days, book):
        for row in rows(book, "Steam logs", "Date"):
            if not (on := as_date(row["Date"])):
                continue
            readings = {}
            for stage, column in (("start", "Start gas reading (m3)"), ("stop", "End gas reading (m3)")):
                if (value := number(row[column])) is not None:
                    readings["gas", stage] = self.fix("workbook", on, f"gas {stage}", value)
            if not readings:
                continue
            on = self.fix("workbook", on, "date", on)[0]
            day = days.get(on)
            if day is None:
                note = (row["Notes"] or "").strip()
                day = days[on] = {
                    "date": on, "end_date": None, "title": note, "type": guess_type(note), "readings": readings,
                }
            for key, (value, *_) in readings.items():
                if key in day["readings"] and day["readings"][key][0] != value:
                    self.stdout.write(
                        f"Differs: {on} {' '.join(key)}. Using {day['readings'][key][0]:.10g}; workbook has {value:.10g}"
                    )
            day["times"] = as_time(row["Start time"]), as_time(row["End time"])

    def save(self, day):
        on, last = day["date"], day["end_date"] or day["date"]
        obj = OperatingDay(
            date=on, end_date=day["end_date"], title=day["title"][:200], event_type=self.types.get(day["type"])
        )
        obj.full_clean()
        obj.save()
        start, end = day.get("times") or (None, None)
        times = {"start": moment(on, start or time(9)), "stop": moment(last, end or time(16, 30))}
        readings = day["readings"]
        store_rows, notes = [], []
        for (meter, stage), (value, old, why) in readings.items():
            series = self.series[meter]
            if meter == "electricity" and Reading.objects.filter(in_window(on, last), series=series).exists():
                continue  # the Pi's own readings are better
            if stage == "start" and (meter, "light_up") in readings:
                # Anything used before lighting up is not the boiler's, so the day starts from light-up.
                notes.append((times["start"], f"{meter.capitalize()} meter was at {value:.10g} before light-up."))
                continue
            ts = times["stop" if stage == "stop" else "start"]
            store_rows.append((series.pk, ts, value, ESTIMATED if old is None else CORRECTED))
            if old is not None:
                notes.append((ts, f"{meter.capitalize()} {stage} corrected from {old:.10g} to {value:.10g}. {why}"))
        store(store_rows)
        LogEntry.objects.bulk_create(LogEntry(ts=ts, text=text) for ts, text in notes)

    def compare(self, day, held):
        """Point out changes made to the spreadsheet since a day was added."""
        if Sheet.objects.filter(date=held.date, status=Sheet.Status.APPROVED).exists():
            return
        for (meter, stage), (value, *_) in day["readings"].items():
            if meter == "electricity" or (stage == "start" and (meter, "light_up") in day["readings"]):
                continue
            readings = Reading.objects.filter(in_window(held.date, held.end_date), series=self.series[meter])
            if not readings.filter(value=value).exists():
                self.stdout.write(f"Changed since import, not updated: {held.date} {meter} {stage} is now {value:.10g}")

    def add_historic(self, book):
        series = {(s.asset.name, s.key): s for s in Series.objects.filter(asset__name__in=OLD_BOILERS)}
        names = {"Lanc": "Lancashire boiler", "Lancashire": "Lancashire boiler"}
        added = 0
        for row in book["Historic Data"].iter_rows(values_only=True, max_col=6):
            on, boiler = as_date(row[0]), row[1]
            # The Beel boiler's days are also in Raw Data.
            if not on or not boiler or boiler.startswith("Beel"):
                continue
            on, old, why = self.fix("historic", on, "date", on)
            boiler = names.get(boiler, boiler if boiler.endswith("boiler") else f"{boiler} boiler")
            if (boiler, "gas") not in series:
                raise CommandError(f"Unknown boiler in Historic Data on {on}: {boiler}")
            ts = moment(on, time(12))
            _, created = OperatingDay.objects.get_or_create(date=on)
            if created and old:
                LogEntry.objects.create(ts=ts, text=f"Date corrected from {old}. {why}")
            values = {"hours": number(row[4]), "gas": number(row[5])}
            store([(series[boiler, k].pk, ts, v, ESTIMATED) for k, v in values.items() if v is not None])
            added += created
        self.stdout.write(f"Added {added} days for the older boilers.")

    def report(self):
        """List meter readings that go backwards, for a person to look at."""
        for name in ("gas", "feed", "softened"):
            last = None
            for r in Reading.objects.filter(series=self.series[name]).order_by("ts"):
                if last is not None and r.value < last - TOLERANCE:
                    self.stdout.write(
                        f"Look at: {timezone.localtime(r.ts):%Y-%m-%d} {name} is {r.value:.10g}, below {last:.10g} before it"
                    )
                last = r.value
