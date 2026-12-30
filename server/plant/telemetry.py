"""Validate and store sensor readings. Used by the Pi's uploads and the InfluxDB import."""

import math
from datetime import datetime, timezone

from .models import Telemetry

BOOLS = {"running", "lockout", "feedpump"}
FLOATS = {
    f.name for f in Telemetry._meta.get_fields() if f.get_internal_type() == "FloatField"
}
# The I/O module reports this when a temperature input is disconnected.
DISCONNECTED = 3276.7


def clean_fields(raw):
    """Return known, usable values keyed by column name. Anything else is dropped."""
    out = {}
    for name, value in raw.items():
        name = "kwh" if name == "kWh" else name
        if name in BOOLS and isinstance(value, bool):
            out[name] = value
        elif name in FLOATS and isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                value = float(value)
            except OverflowError:
                continue
            if not math.isfinite(value):
                continue
            if name.startswith("temp") and value >= DISCONNECTED:
                continue
            out[name] = value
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


def store(rows):
    """Insert readings, ignoring any already stored, so a batch can safely be sent twice."""
    Telemetry.objects.bulk_create(rows, ignore_conflicts=True, batch_size=1000)
