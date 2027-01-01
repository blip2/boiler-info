import csv
import io
import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from plant.models import Reading, Series
from plant.readings import clean_fields, pi_series, store, thin, tidy, vacuum

DAY = timedelta(days=1)


def utc_day(text):
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def rfc3339(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Command(BaseCommand):
    help = (
        "Copy boiler history from InfluxDB, one day at a time, thinning it on the way. Safe to repeat. "
        "Reads the API token from INFLUX_TOKEN."
    )

    def add_arguments(self, parser):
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
        day = options["start"]
        end = (options["end"] or datetime.now(timezone.utc)) + (DAY if options["end"] else timedelta())
        full_detail = datetime.now(timezone.utc) - settings.FULL_DETAIL_DAYS * DAY
        self.series = pi_series()
        source_rows = unusable = stored = removed = 0
        while day < end:
            stop = min(day + DAY, end)
            batch, day_rows = [], 0
            for ts, raw in self.rows(options["bucket"], day, stop):
                day_rows += 1
                fields = clean_fields(raw, self.series)
                batch += [(pk, ts, value, Reading.Quality.MEASURED) for pk, value in fields]
                unusable += not fields
                if len(batch) >= 50000:
                    stored += len(batch)
                    store(batch)
                    batch = []
            if day_rows:
                stored += len(batch)
                store(batch)
                # Handwritten readings of the Pi's own meter are only needed where it has none.
                Reading.objects.filter(
                    series__in=self.series.values(), ts__gte=day, ts__lt=stop, quality__gt=0
                ).delete()
                if stop <= full_detail:
                    removed += sum(thin(s, stop) for s in Series.objects.exclude(tolerance=None))
                    vacuum()
                self.stdout.write(f"{day:%Y-%m-%d}  {day_rows}")
            source_rows += day_rows
            day += DAY
        tidy()
        self.stdout.write(
            f"Read {source_rows} rows holding {stored} values. {unusable} rows had no usable values. "
            f"Thinning removed {removed} values that repeated the one before."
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
                    k: (v == "true") if v in ("true", "false") else number(v)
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
