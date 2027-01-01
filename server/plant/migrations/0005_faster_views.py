from django.db import migrations

# The same columns and figures as in 0002, found by looking up each series and time in the index.
VIEWS = """
CREATE OR REPLACE VIEW public_data.daily_amount AS
SELECT w.day_id, w.date, s.asset, s.asset_type, s.key, r.total
FROM plant_day_window w
CROSS JOIN plant_public_series s
CROSS JOIN LATERAL (
    SELECT sum(x.value) AS total FROM plant_reading x
    WHERE x.series_id = s.id AND x.ts >= w.starts AND x.ts < w.ends
) r
WHERE s.kind = 'amount' AND r.total IS NOT NULL;

-- A device that was off for longer than max_gap has no next reading here. Looking no further than that
-- means only one year's partition is searched, not all of them.
CREATE OR REPLACE VIEW public_data.state AS
SELECT r.ts, s.asset, s.asset_type, s.key, r.value = 1 AS "on", n.ts AS until,
       coalesce(extract(epoch FROM n.ts - r.ts)::float8, CASE WHEN s.max_gap IS NOT NULL THEN 0 END) AS seconds
FROM plant_public_series s
JOIN plant_reading r ON r.series_id = s.id
LEFT JOIN LATERAL (
    SELECT x.ts FROM plant_reading x
    WHERE x.series_id = r.series_id AND x.ts > r.ts
      AND x.ts <= CASE WHEN s.max_gap IS NULL THEN 'infinity' ELSE r.ts + make_interval(secs => s.max_gap) END
    ORDER BY x.ts LIMIT 1
) n ON true
WHERE s.kind = 'state';
"""


class Migration(migrations.Migration):
    dependencies = [("plant", "0004_crown_and_base_temperature")]
    operations = [migrations.RunSQL(VIEWS, migrations.RunSQL.noop)]
