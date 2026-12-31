from django.db import migrations

# The names the Pi's old dashboards used for temp2 and temp3.
NAMES = [
    ("temperature_2", "Temperature 2", "crown_temperature", "Crown temperature"),
    ("temperature_3", "Temperature 3", "base_temperature", "Base temperature"),
]


def rename(apps, schema_editor):
    series = apps.get_model("plant", "Series").objects.filter(asset__name="Beel boiler")
    for old_key, _, key, name in NAMES:
        series.filter(key=old_key).update(key=key, name=name)


def undo(apps, schema_editor):
    series = apps.get_model("plant", "Series").objects.filter(asset__name="Beel boiler")
    for old_key, old_name, key, _ in NAMES:
        series.filter(key=key).update(key=old_key, name=old_name)


class Migration(migrations.Migration):
    dependencies = [("plant", "0003_scans")]
    operations = [migrations.RunPython(rename, undo)]
