import io
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase

from plant.management.commands.import_influx import parse_time
from plant.models import Asset, Device, OperatingDay, Reading, Series, Tariff
from plant.readings import store, thin

T0 = 1_798_637_553_476_123_456


def query(sql):
    with connection.cursor() as c:
        c.execute(sql)
        return c.fetchall()


def values():
    return {r.series.pi_field: r.value for r in Reading.objects.select_related("series")}


class IngestTests(TestCase):
    def setUp(self):
        self.device = Device(name="pi")
        self.token = self.device.new_token()
        self.device.save()

    def send(self, readings, token=None, raw=None):
        return self.client.post(
            "/ops/api/ingest/",
            raw if raw is not None else json.dumps({"readings": readings}),
            content_type="application/json",
            headers={"Authorization": f"Bearer {token or self.token}"},
        )

    def test_stores_reading(self):
        r = self.send([{"ts": T0, "clock_ok": True, "fields": {"running": True, "kWh": 4915.4}}])
        self.assertEqual(r.json(), {"received": 1, "unusable": 0})
        self.assertEqual(values(), {"running": 1, "kWh": 4915.4})
        self.assertEqual({(r.ts.microsecond, r.quality) for r in Reading.objects.all()}, {(476123, 0)})

    def test_unsynchronised_clock_is_marked(self):
        self.send([{"ts": T0, "clock_ok": False, "fields": {"kw": 1}}])
        self.assertEqual(Reading.objects.get().quality, Reading.Quality.TIME_ESTIMATED)

    def test_wildly_wrong_clock_does_not_block_the_queue(self):
        r = self.send([{"ts": 1000, "fields": {"kw": 1}}, {"ts": T0 * 2, "fields": {"kw": 1}}])
        self.assertEqual(r.json(), {"received": 2, "unusable": 0})
        self.assertEqual(query("SELECT count(*) FROM plant_reading_default"), [(2,)])

    def test_same_batch_twice_is_stored_once(self):
        batch = [{"ts": T0 + i * 10**9, "fields": {"kw": 1.0}} for i in range(3)]
        self.send(batch)
        self.assertEqual(self.send(batch).status_code, 200)
        self.assertEqual(Reading.objects.count(), 3)

    def test_bad_readings_do_not_block_good_ones(self):
        r = self.send(
            [
                {"ts": T0, "fields": {"kw": 1}},
                {"ts": "yesterday", "fields": {"kw": 1}},
                {"ts": 10**40, "fields": {"kw": 1}},
                {"ts": T0 + 1000, "fields": {"unknown": 1}},
                {"ts": T0 + 2000, "fields": {"kw": 10**400}},
                {"fields": {"kw": 1}},
                "nonsense",
                {"ts": T0 + 3000, "fields": None},
            ]
        )
        self.assertEqual(r.json(), {"received": 1, "unusable": 7})

    def test_disconnected_sensor_and_nan_dropped(self):
        self.send(None, raw=f'{{"readings":[{{"ts":{T0},"fields":{{"temp1":98.4,"temp2":3276.7,"kw":NaN}}}}]}}')
        self.assertEqual(values(), {"temp1": 98.4})

    def test_refuses_bad_requests(self):
        self.assertEqual(self.send([], token="wrong").status_code, 401)
        self.assertEqual(self.client.post("/ops/api/ingest/").status_code, 401)
        self.assertEqual(self.send(None, raw="{").status_code, 400)
        self.assertEqual(self.send([{}] * 1001).status_code, 400)
        self.assertEqual(self.client.get("/ops/api/ingest/").status_code, 405)


class SeriesTests(TestCase):
    start = datetime(2026, 12, 29, 9, 20, tzinfo=timezone.utc)

    def add(self, series, points):
        store([(series.pk, self.start + timedelta(seconds=t), v, 0) for t, v in points])

    def held(self, series):
        found = Reading.objects.filter(series=series).order_by("ts")
        return [((r.ts - self.start).total_seconds(), r.value) for r in found]

    def thin(self, series, until):
        return thin(series, self.start + timedelta(seconds=until))

    def test_run_time_ignores_gaps(self):
        burner = Series.objects.get(pi_field="running")
        # On for 10 s, then nothing for an hour, then off.
        self.add(burner, [(0, 1), (5, 1), (10, 1), (3610, 0), (3615, 0)])
        sql = """SELECT sum(seconds) FILTER (WHERE "on"), sum(seconds) FROM public_data.state WHERE key = 'burner'"""
        self.assertEqual(query(sql), [(10.0, 15.0)])
        self.thin(burner, 5000)
        self.assertEqual(self.held(burner), [(0, 1), (10, 1), (3610, 0), (3615, 0)])
        self.assertEqual(query(sql), [(10.0, 15.0)])

    def test_thinning_keeps_changes_and_a_reading_each_minute(self):
        pressure = Series.objects.get(pi_field="pressure")
        points = [(t, 5 + (0.01 if t % 20 else 0)) for t in range(0, 200, 10)] + [(200, 6), (210, 6), (220, 5)]
        self.add(pressure, points)
        self.thin(pressure, 215)
        kept = self.held(pressure)
        self.assertEqual([t for t, _ in kept], [0, 60, 120, 180, 200, 220])
        # Anything newer than the cut-off is untouched, and a repeat removes nothing.
        self.assertEqual(self.thin(pressure, 215), 0)
        Series.objects.update(thinned_to=None)
        self.assertEqual(self.thin(pressure, 215), 0)

    def test_late_readings_are_thinned(self):
        pressure = Series.objects.get(pi_field="pressure")
        self.add(pressure, [(t, 5) for t in range(1000, 1100, 10)])
        self.thin(pressure, 2000)
        self.add(pressure, [(t, 5) for t in range(0, 100, 10)])
        self.assertGreater(self.thin(pressure, 2000), 0)
        self.assertEqual([t for t, _ in self.held(pressure)], [0, 60, 90, 1000, 1060, 1090])

    def test_strokes_and_repeated_doses_add_up_and_are_never_thinned(self):
        triple = Asset.objects.get(name="Triple")
        strokes = Series.objects.create(asset=triple, key="strokes", name="Strokes", kind="amount", pi_field="triple")
        dose = Series.objects.get(asset__name="Water treatment")
        device = Device(name="stroke counter")
        token = device.new_token()
        device.save()
        t0 = int(self.start.timestamp()) * 10**9
        self.client.post(
            "/ops/api/ingest/", json.dumps({"readings": [{"ts": t0 + i * 10**9, "fields": {"triple": 1}} for i in range(30)]}),
            content_type="application/json", headers={"Authorization": f"Bearer {token}"},
        )
        self.add(dose, [(0, 70), (3600, 70)])
        call_command("thin_readings", stdout=io.StringIO())
        OperatingDay.objects.create(date=date(2026, 12, 29))
        self.assertEqual(
            dict(query("SELECT asset, total FROM public_data.daily_amount")), {"Triple": 30, "Water treatment": 140}
        )
        self.assertEqual(self.held(strokes)[0], (0, 1))
        with self.assertRaises(ValidationError):
            strokes.tolerance, strokes.max_gap = 0, 60
            strokes.full_clean()


class TariffTests(TestCase):
    def tariff(self, start, end, fuel="gas", **kw):
        t = Tariff(fuel=fuel, valid_from=start, valid_to=end, unit_rate=Decimal("6.054"), **kw)
        t.full_clean()
        t.save()

    def test_yearly_ranges(self):
        self.tariff(date(2024, 1, 1), date(2024, 12, 31))
        self.tariff(date(2025, 1, 1), None)
        self.tariff(date(2025, 1, 1), None, fuel="electricity")
        with self.assertRaisesMessage(ValidationError, "overlap"):
            self.tariff(date(2024, 12, 31), date(2025, 6, 1))
        with self.assertRaisesMessage(ValidationError, "before the first"):
            self.tariff(date(2023, 6, 1), date(2023, 1, 1))

    def test_price_matches_the_spreadsheet(self):
        self.tariff(date(2024, 1, 1), None)
        with connection.cursor() as c:
            c.execute("SELECT pounds_per_kwh FROM public_data.tariff")
            self.assertAlmostEqual(float(c.fetchone()[0]), 0.063567, places=6)

    def test_electricity_day_and_night_cost(self):
        call_command("load_tariffs", stdout=io.StringIO())
        with connection.cursor() as c:
            c.execute(
                "SELECT pounds_per_kwh, pounds_per_kwh_night FROM public_data.tariff"
                " WHERE fuel = 'electricity' ORDER BY valid_from"
            )
            old, *new = c.fetchall()
            c.execute("SELECT count(*) FROM public_data.tariff WHERE fuel = 'gas' AND pounds_per_kwh_night IS NULL")
            self.assertEqual(c.fetchone()[0], 2)
        self.assertAlmostEqual(float(old[0]), 0.333324)  # (27.002 + 0.775) + 20%
        self.assertAlmostEqual(float(old[1]), 0.239688)
        self.assertEqual(len(new), 2)
        for day, night in new:
            self.assertAlmostEqual(float(day), 0.22953)  # 21.86 + 5%, no levy
            self.assertAlmostEqual(float(night), 0.178395)

    def test_load_tariffs_keeps_later_edits(self):
        call_command("load_tariffs", stdout=io.StringIO())
        gas = Tariff.objects.get(fuel="gas", valid_from=date(2024, 11, 1))
        self.assertEqual((gas.unit_rate, gas.valid_to), (Decimal("6.054"), date(2027, 10, 31)))
        before = Tariff.objects.get(fuel="gas", valid_to=date(2024, 10, 31))
        self.assertEqual((before.unit_rate, before.standing_charge), (Decimal("4.052"), 110))
        Tariff.objects.filter(pk=gas.pk).update(vat_percent=20)
        call_command("load_tariffs", stdout=io.StringIO())
        gas.refresh_from_db()
        self.assertEqual(gas.vat_percent, 20)


class ParseTimeTests(TestCase):
    def test_precision(self):
        self.assertEqual(parse_time("2026-01-02T03:04:05.123456789Z").microsecond, 123456)
        self.assertEqual(parse_time("2026-01-02T03:04:05.1Z").microsecond, 100000)
        self.assertEqual(parse_time("2026-01-02T03:04:05Z").microsecond, 0)
