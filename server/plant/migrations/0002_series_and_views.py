from django.db import migrations

G, C, S, A = "gauge", "counter", "state", "amount"
ENGINES = [
    "Easton & Amos", "Dancers End", "Waddon", "Triple", "Bull", "Boulton & Watt", "90 Inch", "Allen",
]
# Asset, type, [(key, name, unit, kind, name the Pi sends, tolerance)].
# Tolerances are a little above the noise of each sensor, measured on 24 October 2026.
SERIES = [
    ("Beel boiler", "boiler", [
        ("burner", "Burner running", "", S, "running", 0),
        ("lockout", "Lockout", "", S, "lockout", 0),
        ("pressure", "Pressure", "bar", G, "pressure", 0.02),
        ("shell_temperature", "Shell temperature", "°C", G, "temp1", 0.2),
        ("temperature_2", "Temperature 2", "°C", G, "temp2", 0.2),
        ("temperature_3", "Temperature 3", "°C", G, "temp3", 0.2),
        ("gauge_pressure", "Pressure read from the gauge", "psi", G, None, None),
        # Sent only during the November 2025 metering.
        ("steam_flow", "Steam flow", "kg/h", G, "steam", 0),
        ("water_flow", "Water flow", "", G, "water", 0),
        ("damper", "Damper", "", G, "damper", 0),
    ]),
    ("Feed pump", "other", [("running", "Running", "", S, "feedpump", 0)]),
    ("Steam main", "other", [("gauge_pressure", "Pressure read from the gauge", "psi", G, None, None)]),
    ("Water treatment", "other", [("dose", "Dose", "ml", A, None, None)]),
    ("Gas meter", "meter", [("volume", "Reading", "m³", C, None, None)]),
    ("Feed water meter", "meter", [
        ("volume", "Reading", "m³", C, None, None),
        ("circulated", "Pumped round without making steam", "m³", A, None, None),
    ]),
    ("Softened water meter", "meter", [("volume", "Reading", "m³", C, None, None)]),
    ("Electricity meter", "meter", [
        ("energy", "Reading", "kWh", C, "kWh", 0.01),
        ("power", "Power", "kW", G, "kw", 0.05),
        *((f"power_{n}", f"Power, phase {n}", "kW", G, f"kw{n}", 0.02) for n in (1, 2, 3)),
        *((f"current_{n}", f"Current, phase {n}", "A", G, f"i{n}", 0.1) for n in (1, 2, 3)),
        *((f"voltage_{n}", f"Voltage, phase {n}", "V", G, f"v{n}", 0.5) for n in (1, 2, 3, 12, 23, 31)),
        ("frequency", "Frequency", "Hz", G, "hz", 0.02),
    ]),
    *((name, "engine", [("running", "Running", "", S, None, None)]) for name in ENGINES),
    *(
        (name, "boiler", [("gas", "Gas used", "m³", A, None, None), ("hours", "Hours run", "h", A, None, None)])
        for name in ("Lancashire boiler", "Stone Vapor boiler")
    ),
]
EVENT_TYPES = ["Steam up", "Warm up", "Hire event", "Special event", "Special run", "Test or inspection"]

# Anonymous Grafana visitors can query everything in this schema, so it must never hold names, scans,
# log entries or titles (which can name customers).
VIEWS = """
CREATE SCHEMA public_data;

-- Operating days run to 04:00, as in plant/readings.py.
CREATE VIEW plant_day_window AS
SELECT d.id AS day_id, d.date, t.name AS event_type,
       (d.date + time '04:00') AT TIME ZONE 'Europe/London' AS starts,
       (coalesce(d.end_date, d.date) + 1 + time '04:00') AT TIME ZONE 'Europe/London' AS ends
FROM plant_operatingday d LEFT JOIN plant_eventtype t ON t.id = d.event_type_id;

CREATE VIEW plant_public_series AS
SELECT s.id, a.name AS asset, a.type AS asset_type, s.key, s.name, s.unit, s.kind, s.max_gap
FROM plant_series s JOIN plant_asset a ON a.id = s.asset_id WHERE s.public;

CREATE VIEW public_data.series AS
SELECT asset, asset_type, key, name, unit, kind FROM plant_public_series;

CREATE VIEW public_data.reading AS
SELECT r.ts, s.asset, s.key, r.value, r.quality
FROM plant_public_series s JOIN plant_reading r ON r.series_id = s.id;

-- Each on (1) or off (0) with how long it lasted. A gap longer than the series allows means the
-- device was off, so it counts as nothing.
CREATE VIEW public_data.state AS
SELECT r.ts, s.asset, s.asset_type, s.key, r.value = 1 AS "on", n.ts AS until,
       CASE WHEN s.max_gap IS NULL OR n.ts - r.ts <= make_interval(secs => s.max_gap)
            THEN extract(epoch FROM n.ts - r.ts)::float8 ELSE 0 END AS seconds
FROM plant_public_series s
JOIN plant_reading r ON r.series_id = s.id
LEFT JOIN LATERAL (
    SELECT x.ts FROM plant_reading x WHERE x.series_id = r.series_id AND x.ts > r.ts ORDER BY x.ts LIMIT 1
) n ON true
WHERE s.kind = 'state';

CREATE VIEW public_data.engine_run AS
SELECT ((ts - interval '4 hours') AT TIME ZONE 'Europe/London')::date AS date, asset AS engine,
       ts AS started, until AS ended, seconds / 3600 AS hours
FROM public_data.state WHERE asset_type = 'engine' AND key = 'running' AND "on";

CREATE VIEW public_data.operating_day AS
SELECT d.id AS day_id, d.date, d.end_date, d.number, t.name AS event_type
FROM plant_operatingday d LEFT JOIN plant_eventtype t ON t.id = d.event_type_id;

-- Counters: use on each operating day, and between it and the reading before. NULL where a reading is
-- missing or the meter was replaced.
CREATE VIEW public_data.daily_meter AS
SELECT w.day_id, w.date, s.asset, s.key, a.value AS first_value, z.value AS last_value,
       CASE WHEN z.ts > a.ts AND z.value >= a.value THEN z.value - a.value END AS used,
       CASE WHEN a.value >= p.value THEN a.value - p.value END AS used_since_previous
FROM plant_day_window w
CROSS JOIN plant_public_series s
JOIN LATERAL (
    SELECT ts, value FROM plant_reading WHERE series_id = s.id AND ts >= w.starts AND ts < w.ends
    ORDER BY ts LIMIT 1
) a ON true
JOIN LATERAL (
    SELECT ts, value FROM plant_reading WHERE series_id = s.id AND ts >= w.starts AND ts < w.ends
    ORDER BY ts DESC LIMIT 1
) z ON true
LEFT JOIN LATERAL (
    SELECT value FROM plant_reading WHERE series_id = s.id AND ts < w.starts ORDER BY ts DESC LIMIT 1
) p ON true
WHERE s.kind = 'counter';

-- Amounts, such as doses, added up for each operating day.
CREATE VIEW public_data.daily_amount AS
SELECT w.day_id, w.date, s.asset, s.asset_type, s.key, sum(r.value) AS total
FROM plant_day_window w
CROSS JOIN plant_public_series s
JOIN plant_reading r ON r.series_id = s.id AND r.ts >= w.starts AND r.ts < w.ends
WHERE s.kind = 'amount'
GROUP BY w.day_id, w.date, s.asset, s.asset_type, s.key;

CREATE VIEW public_data.tariff AS
SELECT fuel, valid_from, valid_to, unit_rate, night_rate, climate_levy, standing_charge, vat_percent,
       (unit_rate + climate_levy) * (1 + vat_percent / 100) / 100 AS pounds_per_kwh,
       (night_rate + climate_levy) * (1 + vat_percent / 100) / 100 AS pounds_per_kwh_night
FROM plant_tariff;

-- 1.02264 * 39.2 / 3.6 converts gas m3 to kWh the way the bills do, at a typical calorific value.
-- Electricity is costed at the day rate. Standing charges are left out.
-- Feed water used for steam is not known for a warm-up unless the circulated amount was recorded.
CREATE VIEW public_data.daily_use AS
SELECT d.day_id, d.date, d.event_type, u.gas_m3,
       u.gas_m3 * 1.02264 * 39.2 / 3.6 AS gas_kwh,
       u.gas_m3 * 1.02264 * 39.2 / 3.6 * gt.pounds_per_kwh::float8 AS gas_cost,
       g.used_since_previous AS other_gas_m3,
       e.used AS electricity_kwh,
       e.used * et.pounds_per_kwh::float8 AS electricity_cost,
       f.used AS feed_m3,
       CASE WHEN c.total IS NOT NULL OR d.event_type IS DISTINCT FROM 'Warm up'
            THEN f.used - coalesce(c.total, 0) END AS feed_steamed_m3,
       s.used AS softened_m3,
       t.total AS treatment_ml
FROM plant_day_window d
LEFT JOIN public_data.daily_meter g ON g.day_id = d.day_id AND g.asset = 'Gas meter' AND g.key = 'volume'
LEFT JOIN public_data.daily_meter e ON e.day_id = d.day_id AND e.asset = 'Electricity meter' AND e.key = 'energy'
LEFT JOIN public_data.daily_meter f ON f.day_id = d.day_id AND f.asset = 'Feed water meter' AND f.key = 'volume'
LEFT JOIN public_data.daily_meter s ON s.day_id = d.day_id AND s.asset = 'Softened water meter' AND s.key = 'volume'
LEFT JOIN public_data.daily_amount c ON c.day_id = d.day_id AND c.asset = 'Feed water meter' AND c.key = 'circulated'
LEFT JOIN public_data.daily_amount t ON t.day_id = d.day_id AND t.asset = 'Water treatment' AND t.key = 'dose'
-- The older boilers have daily totals instead of meter readings.
CROSS JOIN LATERAL (
    SELECT coalesce(g.used, (
        SELECT sum(o.total) FROM public_data.daily_amount o
        WHERE o.day_id = d.day_id AND o.asset_type = 'boiler' AND o.key = 'gas'
    )) AS gas_m3
) u
LEFT JOIN public_data.tariff gt ON gt.fuel = 'gas'
      AND d.date >= gt.valid_from AND (gt.valid_to IS NULL OR d.date <= gt.valid_to)
LEFT JOIN public_data.tariff et ON et.fuel = 'electricity'
      AND d.date >= et.valid_from AND (et.valid_to IS NULL OR d.date <= et.valid_to);
"""

REVERSE = "DROP SCHEMA public_data CASCADE; DROP VIEW plant_public_series, plant_day_window;"


def seed(apps, schema_editor):
    Asset, Series, EventType = (apps.get_model("plant", m) for m in ("Asset", "Series", "EventType"))
    for name, type_, series in SERIES:
        asset = Asset.objects.create(name=name, type=type_)
        for key, label, unit, kind, pi_field, tolerance in series:
            Series.objects.create(
                asset=asset, key=key, name=label, unit=unit, kind=kind, pi_field=pi_field,
                tolerance=tolerance, max_gap=None if pi_field is None else 60,
            )
    for i, name in enumerate(EVENT_TYPES):
        EventType.objects.create(name=name, position=i)


class Migration(migrations.Migration):
    dependencies = [("plant", "0001_initial")]
    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
        migrations.RunSQL(VIEWS, REVERSE),
    ]
