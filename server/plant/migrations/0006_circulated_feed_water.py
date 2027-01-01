from django.db import migrations

# As in 0002, except that feed_steamed_m3 is also unknown on a day that took more than 15 m3 without a note of
# how much was circulated. The boiler steams about 10 m3 at most in a day, so the rest must have been circulated.
VIEW = """
CREATE OR REPLACE VIEW public_data.daily_use AS
SELECT d.day_id, d.date, d.event_type, u.gas_m3,
       u.gas_m3 * 1.02264 * 39.2 / 3.6 AS gas_kwh,
       u.gas_m3 * 1.02264 * 39.2 / 3.6 * gt.pounds_per_kwh::float8 AS gas_cost,
       g.used_since_previous AS other_gas_m3,
       e.used AS electricity_kwh,
       e.used * et.pounds_per_kwh::float8 AS electricity_cost,
       f.used AS feed_m3,
       CASE WHEN c.total IS NOT NULL OR (d.event_type IS DISTINCT FROM 'Warm up' AND f.used <= 15)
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

BEFORE = VIEW.replace(" AND f.used <= 15)", ")")


class Migration(migrations.Migration):
    dependencies = [("plant", "0005_faster_views")]
    operations = [migrations.RunSQL(VIEW, BEFORE)]
