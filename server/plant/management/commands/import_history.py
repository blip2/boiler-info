import csv
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from plant.models import HistoricDay, MeterReading, OperatingDay
from plant.sheets import TOLERANCE, first_and_last, stored_readings

# Columns of the Raw Data tab. Burner and pump figures are left out, because the Pi's data gives them.
METERS = {
    "Feed Reading": "feed", "Makeup Reading": "softened",
    "Gas (m3)": "gas", "Elec Reading (kWh)": "electricity",
}
STAGES = {"Start": "start", "Light Up": "light_up", "End": "stop"}
KINDS = {
    "Steam Up": "steam_up", "Warm Up": "warm_up", "Hire Event": "hire",
    "Special Event": "special_event", "Special Run": "special_run",
}


def number(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.0001"))
    except InvalidOperation:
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


def guess_kind(text):
    text = text.lower()
    if "steam up" in text:
        return "steam_up"
    return "warm_up" if "warm" in text else "other"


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
        added = 0
        held = {d.date: d for d in OperatingDay.objects.prefetch_related("readings")}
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
                    "date": on, "end_date": None, "source": "spreadsheet",
                    "description": "", "kind": "", "readings": {},
                }
                power_start = number(row["Elec Reading (kWh)"])
            elif current is None or on < current["date"] or (on - current["date"]).days > 2:
                raise CommandError(f"The {row['Reading']} row for {on} has no Start row.")
            elif on != current["date"]:
                current["end_date"] = on
            current["description"] = current["description"] or (row["Description"] or "").strip()
            if row["Type"]:
                if row["Type"] not in KINDS:
                    raise CommandError(f"Unknown type in Raw Data on {on}: {row['Type']}")
                current["kind"] = KINDS[row["Type"]]
            if stage == "stop":
                # A use that is not simply end minus start was typed in from the Pi's meter.
                power, used = number(row["Elec Reading (kWh)"]), number(row.get("Elec Use (kWh)"))
                if used is not None and (power is None or power_start is None or used != power - power_start):
                    current["electricity_kwh"] = used.quantize(Decimal("0.01"))
            for column, meter in METERS.items():
                value = number(row[column])
                if value is not None:
                    current["readings"][meter, stage] = self.fix("spreadsheet", on, f"{meter} {stage}", value)
        # Some early days are only described in the Usage tab, whose date column has no heading.
        if "Usage" in book.sheetnames:
            for row in book["Usage"].iter_rows(values_only=True, max_col=2):
                day = days.get(as_date(row[0])) if len(row) > 1 else None
                if day and not day["description"] and row[1]:
                    day["description"] = row[1].strip()
        for day in days.values():
            day["kind"] = day["kind"] or guess_kind(day["description"])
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
                    "date": on, "end_date": None, "source": "workbook",
                    "description": note, "kind": guess_kind(note), "readings": readings,
                }
            for key, (value, *_) in readings.items():
                if key in day["readings"] and day["readings"][key][0] != value:
                    self.stdout.write(
                        f"Differs: {on} {' '.join(key)}. Using {day['readings'][key][0]:f}; workbook has {value:f}"
                    )
            day["steam_start"] = as_time(row["Start time"])
            day["steam_end"] = as_time(row["End time"])

    def save(self, day):
        readings = day.pop("readings")
        obj = OperatingDay(**day)
        obj.full_clean()
        obj.save()
        MeterReading.objects.bulk_create(
            MeterReading(day=obj, meter=m, stage=s, value=v, original_value=old, note=why)
            for (m, s), (v, old, why) in readings.items()
        )

    def compare(self, day, held):
        """Point out changes made to the spreadsheet since a day was added."""
        if held.source == "paper":
            return
        old = {(r.meter, r.stage): r.value for r in held.readings.all()}
        for key, (value, *_) in day["readings"].items():
            if old.get(key) != value:
                self.stdout.write(f"Changed since import, not updated: {held.date} {' '.join(key)} is now {value:f}")

    def add_historic(self, book):
        added = 0
        for row in book["Historic Data"].iter_rows(values_only=True, max_col=6):
            on, boiler = as_date(row[0]), row[1]
            # The Beel boiler's days are also in Raw Data.
            if not on or not boiler or boiler.startswith("Beel"):
                continue
            on, _, note = self.fix("historic", on, "date", on)
            boiler = {"Lanc": "Lancashire"}.get(boiler, boiler)
            _, created = HistoricDay.objects.get_or_create(
                date=on, boiler=boiler, defaults={"hours": row[4], "gas_m3": number(row[5]), "note": note}
            )
            added += created
        self.stdout.write(f"Added {added} days for the older boilers.")

    def report(self):
        """List readings that go backwards, for a person to look at."""
        last = {}
        for day in OperatingDay.objects.order_by("date").prefetch_related("readings"):
            for meter, stages in stored_readings(day).items():
                start, end = first_and_last(stages)
                if start is not None and end is not None and end < start:
                    self.stdout.write(f"Look at: {day.date} {meter} ends at {end:f}, below its start of {start:f}")
                if start is not None and meter in last and start < last[meter] - TOLERANCE:
                    self.stdout.write(
                        f"Look at: {day.date} {meter} starts at {start:f}, {last[meter] - start:f} below the day before"
                    )
                if end is not None:
                    last[meter] = end
