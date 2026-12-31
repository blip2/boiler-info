from django.db import migrations

# In the order of the paper form. Allen is not on the form.
ENGINES = [
    "Easton & Amos", "Dancers End", "Waddon", "Triple", "Bull", "Boulton & Watt", "90 Inch", "Allen",
]

# Names, comments, log text and descriptions (which can name customers) are left out,
# because anonymous Grafana visitors can read this schema.
SQL = """
CREATE VIEW public_data.operating_day AS
SELECT id, date, end_date, number, kind, source, steam_start, steam_end, treatment_70ml, treatment_1000ml
FROM plant_operatingday;

CREATE VIEW public_data.meter_reading AS
SELECT d.date, r.day_id, r.meter, r.stage, r.value::float8 AS value
FROM plant_meterreading r JOIN plant_operatingday d ON d.id = r.day_id;

CREATE VIEW public_data.engine_run AS
SELECT d.date, r.day_id, e.name AS engine, r.kind, r.start AS started, r."end" AS ended,
       extract(epoch FROM r."end" - r.start)::float8 / 3600 AS hours
FROM plant_enginerun r JOIN plant_engine e ON e.id = r.engine_id JOIN plant_operatingday d ON d.id = r.day_id;

CREATE VIEW public_data.burner_period AS
SELECT d.date, b.day_id, b."on" AS started, b.off AS ended
FROM plant_burnerperiod b JOIN plant_operatingday d ON d.id = b.day_id;

CREATE VIEW public_data.boiler_log AS
SELECT day_id, time, boiler_psi::float8 AS boiler_psi, line_psi::float8 AS line_psi
FROM plant_logentry WHERE time IS NOT NULL AND (boiler_psi IS NOT NULL OR line_psi IS NOT NULL);

CREATE VIEW public_data.historic_day AS
SELECT date, boiler, hours::float8 AS hours, gas_m3::float8 AS gas_m3 FROM plant_historicday;

-- Use on each day, and since the operating day before. Gas between days is heating and the
-- kitchen, not steaming. NULL where a reading is missing or the meter was replaced.
CREATE VIEW public_data.daily_meter AS
WITH ends AS (
    SELECT d.id AS day_id, d.date, r.meter,
           -- Gas used before lighting up is not the boiler's.
           coalesce(max(value) FILTER (WHERE stage = 'light_up'),
                    max(value) FILTER (WHERE stage = 'start')) AS first_value,
           max(value) FILTER (WHERE stage = 'post_circulating') AS circulated,
           max(value) FILTER (WHERE stage IN ('pre_blowdown', 'post_blowdown', 'stop')) AS last_value
    FROM plant_operatingday d JOIN plant_meterreading r ON r.day_id = d.id
    GROUP BY d.id, d.date, r.meter
)
SELECT e.day_id, e.date, e.meter, e.first_value::float8 AS first_value, e.last_value::float8 AS last_value,
       CASE WHEN e.last_value >= e.first_value THEN (e.last_value - e.first_value)::float8 END AS used,
       -- Water only pumped round to warm the boiler does not count as steamed.
       CASE WHEN e.last_value >= e.first_value
            THEN (e.last_value - coalesce(e.circulated, e.first_value))::float8 END AS used_after_circulating,
       CASE WHEN e.first_value >= p.last_value
            THEN (e.first_value - p.last_value)::float8 END AS used_since_previous_day
FROM ends e
LEFT JOIN LATERAL (
    SELECT x.last_value FROM ends x WHERE x.meter = e.meter AND x.date < e.date ORDER BY x.date DESC LIMIT 1
) p ON true;

-- 1.02264 * 39.2 / 3.6 converts gas m3 to kWh the way the bills do, at a typical calorific value.
-- Electricity is costed at the day rate. Standing charges are left out.
CREATE VIEW public_data.daily_use AS
SELECT d.id AS day_id, d.date, d.kind,
       g.used AS gas_m3,
       g.used * 1.02264 * 39.2 / 3.6 AS gas_kwh,
       g.used * 1.02264 * 39.2 / 3.6 * gt.pounds_per_kwh::float8 AS gas_cost,
       g.used_since_previous_day AS other_gas_m3,
       coalesce(d.electricity_kwh::float8, e.used) AS electricity_kwh,
       coalesce(d.electricity_kwh::float8, e.used) * et.pounds_per_kwh::float8 AS electricity_cost,
       f.used AS feed_m3, f.used_after_circulating AS feed_steamed_m3,
       s.used AS softened_m3
FROM plant_operatingday d
LEFT JOIN public_data.daily_meter g ON g.day_id = d.id AND g.meter = 'gas'
LEFT JOIN public_data.daily_meter e ON e.day_id = d.id AND e.meter = 'electricity'
LEFT JOIN public_data.daily_meter f ON f.day_id = d.id AND f.meter = 'feed'
LEFT JOIN public_data.daily_meter s ON s.day_id = d.id AND s.meter = 'softened'
LEFT JOIN public_data.tariff gt ON gt.fuel = 'gas'
      AND d.date >= gt.valid_from AND (gt.valid_to IS NULL OR d.date <= gt.valid_to)
LEFT JOIN public_data.tariff et ON et.fuel = 'electricity'
      AND d.date >= et.valid_from AND (et.valid_to IS NULL OR d.date <= et.valid_to);
"""

REVERSE = """
DROP VIEW public_data.daily_use, public_data.daily_meter, public_data.historic_day, public_data.boiler_log,
          public_data.burner_period, public_data.engine_run, public_data.meter_reading, public_data.operating_day;
"""


def add_engines(apps, schema_editor):
    Engine = apps.get_model("plant", "Engine")
    for i, name in enumerate(ENGINES):
        Engine.objects.get_or_create(name=name, defaults={"position": i})


class Migration(migrations.Migration):
    dependencies = [("plant", "0005_operating_days")]
    operations = [
        migrations.RunPython(add_engines, migrations.RunPython.noop),
        migrations.RunSQL(SQL, REVERSE),
    ]
