from django.db import migrations

SQL = """
CREATE OR REPLACE VIEW public_data.tariff AS
SELECT fuel, valid_from, valid_to, unit_rate, climate_levy, standing_charge, vat_percent,
       (unit_rate + climate_levy) * (1 + vat_percent / 100) / 100 AS pounds_per_kwh,
       night_rate,
       (night_rate + climate_levy) * (1 + vat_percent / 100) / 100 AS pounds_per_kwh_night
FROM plant_tariff;
"""

# A view cannot lose columns with CREATE OR REPLACE. The grant is restored by setup_grafana_role.
REVERSE = """
DROP VIEW public_data.tariff;
CREATE VIEW public_data.tariff AS
SELECT fuel, valid_from, valid_to, unit_rate, climate_levy, standing_charge, vat_percent,
       (unit_rate + climate_levy) * (1 + vat_percent / 100) / 100 AS pounds_per_kwh
FROM plant_tariff;
"""


class Migration(migrations.Migration):
    dependencies = [("plant", "0003_night_rate")]
    operations = [migrations.RunSQL(SQL, REVERSE)]
