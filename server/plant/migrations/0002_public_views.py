from django.db import migrations

# Anonymous Grafana visitors can query everything in this schema, so it must never hold
# names, signatures, scans or free-text comments.
SQL = """
CREATE SCHEMA public_data;

CREATE VIEW public_data.telemetry AS
SELECT ts, clock_ok, running, lockout, feedpump, pressure, temp1, temp2, temp3,
       i1, i2, i3, v1, v2, v3, v12, v23, v31, kw, kw1, kw2, kw3, hz, kwh,
       steam, water, damper
FROM plant_telemetry;

-- Each on/off reading with how long it lasted. A gap of over a minute means the Pi was
-- off, so it counts as nothing.
CREATE VIEW public_data.boiler_state AS
SELECT t.ts, t.running, t.feedpump, t.lockout,
       CASE WHEN n.ts - t.ts <= interval '60 seconds'
            THEN extract(epoch FROM n.ts - t.ts)::float8 ELSE 0 END AS seconds
FROM plant_telemetry t
LEFT JOIN LATERAL (
    SELECT x.ts FROM plant_telemetry x
    WHERE x.device_id = t.device_id AND x.ts > t.ts AND x.running IS NOT NULL
    ORDER BY x.ts LIMIT 1
) n ON true
WHERE t.running IS NOT NULL;

CREATE VIEW public_data.tariff AS
SELECT fuel, valid_from, valid_to, unit_rate, climate_levy, standing_charge, vat_percent,
       (unit_rate + climate_levy) * (1 + vat_percent / 100) / 100 AS pounds_per_kwh
FROM plant_tariff;
"""


class Migration(migrations.Migration):
    dependencies = [("plant", "0001_initial")]
    operations = [migrations.RunSQL(SQL, "DROP SCHEMA public_data CASCADE")]
