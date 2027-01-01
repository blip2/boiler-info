"""Store and thin readings. Used by the Pi's uploads, the imports and paper sheets."""

import math
from datetime import datetime, time, timedelta, timezone

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone as local

from .models import Reading, Series

# The I/O module reports this when a temperature input is disconnected.
DISCONNECTED = 3276.7


def pi_series():
    return {s.pi_field: s for s in Series.objects.exclude(pi_field=None)}


def clean_fields(raw, series):
    """Return [(series id, value)] for the known, usable values. Anything else is dropped."""
    out = []
    for name, value in raw.items():
        s = series.get(name)
        if s is None or not isinstance(value, (bool, int, float)):
            continue
        if isinstance(value, bool) != (s.kind == Series.Kind.STATE):
            continue
        try:
            value = float(value)
        except OverflowError:
            continue
        if not math.isfinite(value) or (name.startswith("temp") and value >= DISCONNECTED):
            continue
        out.append((s.pk, value))
    return out


def from_ns(ns):
    """Nanoseconds since 1970 to a datetime, truncated to the microseconds Postgres stores."""
    if isinstance(ns, bool) or not isinstance(ns, int):
        raise ValueError("timestamp must be an integer")
    seconds, rest = divmod(ns, 1_000_000_000)
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=rest // 1000)
    except (OverflowError, OSError) as e:
        raise ValueError("timestamp out of range") from e


@transaction.atomic
def store(rows):
    """Insert (series id, ts, value, quality) rows. Any already stored are left alone, so a batch can be sent twice."""
    if not rows:
        return
    ids, times, values, qualities = zip(*rows)
    with connection.cursor() as c:
        c.execute(
            "INSERT INTO plant_reading (series_id, ts, value, quality)"
            " SELECT * FROM unnest(%s::smallint[], %s::timestamptz[], %s::float8[], %s::smallint[])"
            " ON CONFLICT DO NOTHING",
            [list(ids), list(times), [float(v) for v in values], [int(q) for q in qualities]],
        )
        # Data that arrives late, after a long time offline, still has to be thinned.
        oldest = min(times)
        c.execute(
            "UPDATE plant_series SET thinned_to = %s WHERE id = ANY(%s) AND thinned_to > %s",
            [oldest, list(set(ids)), oldest],
        )


@transaction.atomic
def thin(series, before):
    """Keep only changes larger than the tolerance in readings older than `before`. Returns the number removed.

    One reading is also kept at least every max_gap seconds, along with the last before any longer
    gap. On and off times, and when the device was running, therefore stay exact. Repeating it
    removes nothing more.
    """
    series = Series.objects.select_for_update(of=("self",)).get(pk=series.pk)
    if series.tolerance is None or (series.thinned_to and series.thinned_to >= before):
        return 0
    readings = Reading.objects.filter(series=series).order_by("ts")
    kept = None
    if series.thinned_to:
        kept = readings.filter(ts__lt=series.thinned_to).values_list("ts", "value").last()
        readings = readings.filter(ts__gte=series.thinned_to)
    gap = timedelta(seconds=series.max_gap)
    following = readings.filter(ts__gte=before).values_list("ts", "value").first()
    removed, drop = 0, []

    def delete():
        with connection.cursor() as c:
            c.execute("DELETE FROM plant_reading WHERE series_id = %s AND ts = ANY(%s)", [series.pk, drop])
        return len(drop)

    def check(current, next_one):
        nonlocal kept
        if (
            kept is None or next_one is None
            or abs(current[1] - kept[1]) > series.tolerance
            or next_one[0] - kept[0] > gap
        ):
            kept = current
        else:
            drop.append(current[0])

    current = None
    for row in readings.filter(ts__lt=before).values_list("ts", "value").iterator(chunk_size=20000):
        if current:
            check(current, row)
        current = row
        if len(drop) >= 50000:
            removed += delete()
            drop.clear()
    if current:
        check(current, following)
    if drop:
        removed += delete()
    series.thinned_to = before
    series.save(update_fields=["thinned_to"])
    return removed


def thin_all(before):
    return sum(thin(s, before) for s in Series.objects.exclude(tolerance=None))


def vacuum():
    """Reuse the space from thinned readings, and update the statistics that queries are planned with.

    PostgreSQL does not do the second part by itself for a partitioned table. Not possible inside a transaction.
    """
    if not connection.in_atomic_block:
        with connection.cursor() as c:
            c.execute("VACUUM (ANALYZE) plant_reading")


def window(first, last=None):
    """The start and end of an operating day. It runs to 04:00, so evening events stay on one day."""
    def four(day):
        return local.make_aware(datetime.combine(day, time(4)))

    return four(first), four((last or first) + timedelta(days=1))


def in_window(first, last=None):
    start, end = window(first, last)
    return Q(ts__gte=start, ts__lt=end)


def tidy():
    """Rewrite any year whose index has grown far too big, keeping each series together on the disk.

    Thinning leaves the index mostly empty and each series scattered, so a dashboard showing a year
    needs many thousands of disk reads. Each year is locked while it is rewritten: the Pi keeps its
    readings and sends them again. Returns the tables rewritten.
    """
    if connection.in_atomic_block:
        return []
    with connection.cursor() as c:
        # A new index takes about 40 bytes a reading.
        c.execute("""
            SELECT t.relname, i.relname FROM pg_inherits h
            JOIN pg_class t ON t.oid = h.inhrelid
            JOIN pg_index x ON x.indrelid = t.oid AND x.indisprimary
            JOIN pg_class i ON i.oid = x.indexrelid
            WHERE h.inhparent = 'plant_reading'::regclass
              AND pg_relation_size(i.oid) > greatest(100 * t.reltuples, 10000000)
            ORDER BY 1
        """)
        tables = c.fetchall()
        for table, index in tables:
            c.execute(f'CLUSTER "{table}" USING "{index}"')
            c.execute(f'VACUUM (ANALYZE) "{table}"')
    return [table for table, _ in tables]
