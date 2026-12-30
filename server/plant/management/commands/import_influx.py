import csv
import io
import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone

from django.core.management.base import BaseCommand, CommandError

from plant.models import Device, Telemetry
from plant.telemetry import BOOLS, clean_fields, store

DAY = timedelta(days=1)


def utc_day(text):
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def rfc3339(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Command(BaseCommand):
    help = (
        "Copy boiler history from InfluxDB, one day at a time. Safe to repeat. "
        "Reads the API token from INFLUX_TOKEN."
    )

    def add_arguments(self, parser):
        parser.add_argument("device")
        parser.add_argument("--url", required=True)
        parser.add_argument("--org", default="pi")
        parser.add_argument("--bucket", default="data")
        parser.add_argument("--start", type=utc_day, default="2023-12-01", help="First day, UTC")
        parser.add_argument("--end", type=utc_day, help="Last day, UTC. Default: today")

    def handle(self, **options):
        self.url = f"{options['url'].rstrip('/')}/api/v2/query?org={options['org']}"
        self.token = os.environ.get("INFLUX_TOKEN")
        if not self.token:
            raise CommandError("INFLUX_TOKEN is not set")
        try:
            device = Device.objects.get(name=options["device"])
        except Device.DoesNotExist as e:
            raise CommandError("No such device. Create it with device_token first.") from e

        day = options["start"]
        end = (options["end"] or datetime.now(timezone.utc)) + (DAY if options["end"] else timedelta())
        source_rows = unusable = 0
        before = Telemetry.objects.filter(device=device).count()
        while day < end:
            stop = min(day + DAY, end)
            batch, day_rows = [], 0
            for ts, raw in self.rows(options["bucket"], day, stop):
                day_rows += 1
                fields = clean_fields(raw)
                if fields:
                    batch.append(Telemetry(device=device, ts=ts, **fields))
                else:
                    unusable += 1
            store(batch)
            source_rows += day_rows
            if day_rows:
                self.stdout.write(f"{day:%Y-%m-%d}  {day_rows}")
            day += DAY
        added = Telemetry.objects.filter(device=device).count() - before
        self.stdout.write(
            f"Read {source_rows} rows: {added} added, {unusable} with no usable values, "
            f"{source_rows - added - unusable} already stored."
        )

    def rows(self, bucket, start, stop):
        query = (
            f'from(bucket: {json.dumps(bucket)}) '
            f'|> range(start: {rfc3339(start)}, stop: {rfc3339(stop)}) '
            '|> filter(fn: (r) => r._measurement == "boiler") '
            '|> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value") '
            '|> drop(columns: ["_start", "_stop", "_measurement"])'
        )
        request = urllib.request.Request(
            self.url,
            data=json.dumps({"query": query, "dialect": {"header": True, "annotations": []}}).encode(),
            headers={"Authorization": f"Token {self.token}", "Content-Type": "application/json",
                     "Accept": "application/csv"},
        )
        with urllib.request.urlopen(request, timeout=300) as response:
            header = None
            for line in csv.reader(io.TextIOWrapper(response, "utf-8", newline="")):
                if not line:
                    header = None  # a blank line separates tables
                    continue
                if header is None:
                    header = line
                    if "error" in header:
                        raise CommandError(f"InfluxDB reported an error for {start:%Y-%m-%d}")
                    continue
                record = dict(zip(header, line))
                yield parse_time(record["_time"]), {
                    k: (v == "true") if k in BOOLS else number(v)
                    for k, v in record.items()
                    if v != "" and k not in ("", "result", "table", "_time")
                }


def parse_time(text):
    """RFC 3339 with up to nanoseconds, truncated to microseconds."""
    whole, _, fraction = text.rstrip("Z").partition(".")
    t = datetime.strptime(whole, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return t.replace(microsecond=int(fraction[:6].ljust(6, "0")))


def number(text):
    try:
        return float(text)
    except ValueError:
        return None
