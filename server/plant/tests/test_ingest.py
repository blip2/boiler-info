import io
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase

from plant.management.commands.import_influx import parse_time
from plant.models import Device, Tariff, Telemetry

T0 = 1_798_637_553_476_123_456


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
        t = Telemetry.objects.get()
        self.assertEqual((t.running, t.kwh, t.clock_ok, t.pressure), (True, 4915.4, True, None))
        self.assertEqual(t.ts.microsecond, 476123)

    def test_same_batch_twice_is_stored_once(self):
        batch = [{"ts": T0 + i * 10**9, "fields": {"kw": 1.0}} for i in range(3)]
        self.send(batch)
        self.assertEqual(self.send(batch).status_code, 200)
        self.assertEqual(Telemetry.objects.count(), 3)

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
        t = Telemetry.objects.get()
        self.assertEqual((t.temp1, t.temp2, t.kw), (98.4, None, None))

    def test_refuses_bad_requests(self):
        self.assertEqual(self.send([], token="wrong").status_code, 401)
        self.assertEqual(self.client.post("/ops/api/ingest/").status_code, 401)
        self.assertEqual(self.send(None, raw="{").status_code, 400)
        self.assertEqual(self.send([{}] * 1001).status_code, 400)
        self.assertEqual(self.client.get("/ops/api/ingest/").status_code, 405)

    def test_run_time_ignores_gaps(self):
        start = datetime(2026, 12, 29, 9, 20, tzinfo=timezone.utc)
        # 0-5 s on, 5-10 s on, a kW-only row in between, then off for an hour.
        for s, on in [(0, True), (5, True), (10, True), (3610, False), (3615, False)]:
            Telemetry.objects.create(device=self.device, ts=start + timedelta(seconds=s), running=on)
        Telemetry.objects.create(device=self.device, ts=start + timedelta(seconds=2), kw=1)
        with connection.cursor() as c:
            c.execute("SELECT sum(seconds) FILTER (WHERE running), sum(seconds) FROM public_data.boiler_state")
            self.assertEqual(c.fetchone(), (10.0, 15.0))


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
