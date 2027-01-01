import copy
import io
import tempfile
from datetime import date, datetime
from pathlib import Path

import openpyxl
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from plant.models import LogEntry, OperatingDay, Reading, Series, Sheet
from plant.readings import in_window, store
from plant.sheets import approve, read_sheet, submit

HEAD = ["Date", "Reading", "Description", "Type", "Feed Reading", "Makeup Reading", "Gas (m3)", "Elec Reading (kWh)",
        "Elec Use (kWh)"]


def query(sql):
    with connection.cursor() as c:
        c.execute(sql)
        return c.fetchall()


def held(asset, key="volume", day=None):
    """[(local time, value, quality)] for one series."""
    found = Reading.objects.filter(series__asset__name=asset, series__key=key).order_by("ts")
    if day:
        found = found.filter(in_window(day))
    return [(f"{timezone.localtime(r.ts):%H:%M}", r.value, r.quality) for r in found]


class ImportTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_import(self, extra=()):
        d = datetime
        book = openpyxl.Workbook()
        raw = book.active
        raw.title = "Raw Data"
        for row in [
            HEAD,
            [d(2024, 3, 30), "Start", None, None, 1846, 341, 241646.3, 257],
            [d(2024, 3, 30), "End", "Saturday Steam Up", "Steam Up", 1851.641, 343.167, 242140.6, 258],
            [d(2026, 6, 15), "Start", "Monday/Tuesday - Warming", None, 3581.62, 414.81, 297857.1, None],
            [d(2026, 6, 16), "End", None, "Warm Up", 3631.052, 414.95, 297983.3, None],
            *extra,
        ]:
            raw.append(row)
        old = book.create_sheet("Historic Data")
        old.append([d(2026, 4, 3), "Lanc", None, None, 6.5, 309])
        old.append([d(2023, 12, 28), "Beel", None, None, None, None])
        book.save(self.folder / "sheet.xlsx")

        logs = openpyxl.Workbook()
        tab = logs.active
        tab.title = "Steam logs"
        for row in [
            [None, "Note"],
            ["Date", "Start time", "End time", "Start gas reading (m3)", "End gas reading (m3)", "Notes"],
            [d(2024, 3, 30), 0.375, 0.7, 241646.3, 242140.6, None],
            [d(2024, 7, 9), None, None, 249444.7, 249943.2, None],
            [d(2024, 2, 28), None, None, None, None, None],
        ]:
            tab.append(row)
        logs.save(self.folder / "logs.xlsx")
        out = io.StringIO()
        call_command("import_history", self.folder / "sheet.xlsx", workbook=self.folder / "logs.xlsx", stdout=out)
        return out.getvalue()

    def test_import_corrects_merges_and_can_be_repeated(self):
        self.assertIn("Added 3 days", self.run_import())
        day = date(2024, 3, 30)
        self.assertEqual(OperatingDay.objects.get(date=day).event_type.name, "Steam up")
        # Times come from the workbook, and the second electricity reading is a correction.
        self.assertEqual(held("Gas meter", day=day), [("09:00", 241646.3, 1), ("16:48", 242140.6, 1)])
        self.assertEqual(held("Electricity meter", "energy", day), [("09:00", 257, 1), ("16:48", 311, 2)])
        self.assertIn("Electricity stop corrected from 258 to 311", LogEntry.objects.get(ts__year=2024).text)
        self.assertEqual(OperatingDay.objects.get(date=date(2026, 6, 15)).end_date, date(2026, 6, 16))
        self.assertEqual(held("Lancashire boiler", "gas", date(2016, 4, 3)), [("12:00", 309, 1)])
        self.assertEqual(
            query("SELECT gas_m3 FROM public_data.daily_use WHERE date = '2016-04-03'"), [(309,)]
        )

        Reading.objects.filter(value=242140.6).update(value=1)
        before = Reading.objects.count()
        again = self.run_import([[datetime(2026, 7, 1), "Start", None, None, None, None, 299000, None]])
        self.assertIn("Added 1 days. 3 were already there.", again)
        self.assertIn("Changed since import, not updated: 2024-03-30 gas stop", again)
        self.assertEqual(Reading.objects.count(), before + 1)

    def test_pi_electricity_is_preferred(self):
        energy = Series.objects.get(pi_field="kWh")
        store([(energy.pk, timezone.make_aware(datetime(2024, 3, 30, 10)), 260.5, 0)])
        self.run_import()
        self.assertEqual(held("Electricity meter", "energy", date(2024, 3, 30)), [("10:00", 260.5, 0)])

    def test_typed_electricity_and_light_up(self):
        d = datetime
        self.run_import([
            [d(2024, 12, 27), "Start", None, None, None, None, 257706.5, 1510, 0],
            [d(2024, 12, 27), "Light Up", None, None, None, None, 257800, 1510, 0],
            [d(2024, 12, 27), "End", None, "Warm Up", None, None, 257989.2, 1540, 28.1],
        ])
        rows = query("SELECT electricity_kwh, gas_m3 FROM public_data.daily_use WHERE date = '2024-12-27'")
        self.assertAlmostEqual(rows[0][0], 28.1)
        self.assertAlmostEqual(rows[0][1], 189.2)
        self.assertTrue(LogEntry.objects.filter(text__contains="257706.5 before light-up").exists())

    def test_daily_use_costs_match_tariff(self):
        call_command("load_tariffs", stdout=io.StringIO())
        self.run_import()
        gas, cost, power = query(
            "SELECT gas_m3, gas_cost, electricity_cost FROM public_data.daily_use WHERE date = '2024-03-30'"
        )[0]
        self.assertAlmostEqual(gas, 494.3)
        self.assertAlmostEqual(cost, 494.3 * 1.02264 * 39.2 / 3.6 * 0.04052 * 1.05)
        self.assertAlmostEqual(power, 54 * 0.333324)


SHEET = {
    "date": "2026-10-24", "day_number": 131, "event_type": "Steam up", "form_version": "V1.7",
    "readings": {
        "gas": {"start": "303286.8", "stop": "303812.8"},
        "feed": {"start": 3966.632, "pre_blowdown": 3972.959, "post_blowdown": 3973.586},
    },
    "engine_runs": [
        {"engine": "Triple", "start": "13:00", "end": "16:00"},
        {"engine": "Bull", "start": "1400", "end": "1430"},
    ],
    "log": [
        {"time": "0915", "text": "Burner on"},
        {"time": "0950", "text": "Crown opened full", "boiler_psi": 100, "line_psi": 38},
        {"text": "All stop"},
    ],
    "treatment_70ml": 3,
    "comments": "Private remark",
}


class SheetTests(TestCase):
    def sheet(self, **changes):
        return {**copy.deepcopy(SHEET), **changes}

    def test_nothing_is_live_until_approved(self):
        draft, _ = submit(self.sheet())
        self.assertFalse(OperatingDay.objects.exists())
        day = approve(draft)
        self.assertEqual(day.number, 131)
        self.assertEqual(query("SELECT sum(hours) FROM public_data.engine_run"), [(3.5,)])
        self.assertEqual(held("Gas meter"), [("09:15", 303286.8, 1), ("16:00", 303812.8, 1)])
        self.assertEqual(held("Triple", "running"), [("13:00", 1, 0), ("16:00", 0, 0)])
        self.assertEqual(held("Water treatment", "dose"), [("16:00", 210, 1)])
        self.assertEqual(held("Steam main", "gauge_pressure"), [("09:50", 38, 0)])
        self.assertEqual(
            [(f"{timezone.localtime(e.ts):%H:%M}", e.text) for e in LogEntry.objects.all()],
            [("09:15", "Burner on"), ("09:50", "Crown opened full"), ("09:50", "All stop"), ("16:00", "Private remark")],
        )
        self.assertAlmostEqual(query("SELECT feed_m3 FROM public_data.daily_use")[0][0], 6.954)
        with self.assertRaises(ValidationError):
            approve(draft)

    def test_approval_replaces_earlier_data_but_not_the_pis(self):
        OperatingDay.objects.create(date=date(2026, 10, 24), title="Steam up")
        at = timezone.make_aware(datetime(2026, 10, 24, 9))
        pk = {s.asset.name: s.pk for s in Series.objects.filter(key__in=["volume", "energy"])}
        store([
            (pk["Gas meter"], at, 303286.8, 1), (pk["Gas meter"], at.replace(hour=17), 303811.8, 1),
            (pk["Softened water meter"], at, 465, 1), (pk["Electricity meter"], at, 5, 0),
        ])
        first, warnings = submit(self.sheet())
        self.assertTrue(any("gas end is 303812.8" in w for w in warnings), warnings)
        approve(first)
        self.assertEqual(OperatingDay.objects.get().title, "Steam up")
        self.assertEqual([v for _, v, _ in held("Gas meter")], [303286.8, 303812.8])
        self.assertEqual(len(held("Softened water meter")), 1)
        self.assertEqual(len(held("Electricity meter", "energy")), 1)

        # A second sheet for the day replaces the first, without leaving anything behind.
        again, warnings = submit(self.sheet(engine_runs=[], log=[], treatment_70ml=1))
        self.assertTrue(any("already approved" in w for w in warnings))
        approve(again)
        self.assertEqual(held("Triple", "running"), [])
        self.assertEqual([v for _, v, _ in held("Water treatment", "dose")], [70])
        self.assertEqual([e.text for e in LogEntry.objects.all()], ["Private remark"])
        self.assertEqual(len(held("Gas meter")), 2)

    def test_warm_up_water_is_not_counted_as_steam(self):
        approve(submit(self.sheet(
            event_type="Warm up", engine_runs=[],
            readings={"feed": {"start": 4048.63, "post_circulating": 4104.505}},
        ))[0])
        total, steamed = query("SELECT feed_m3, feed_steamed_m3 FROM public_data.daily_use")[0]
        self.assertAlmostEqual(total, 55.875)
        self.assertAlmostEqual(steamed, 0)

    def test_feed_water_is_unknown_when_circulating_was_not_noted(self):
        for event_type, used, steamed in (("Warm up", 30, None), ("Hire event", 21, None), ("Hire event", 9, 9)):
            with self.subTest(event_type=event_type, used=used):
                OperatingDay.objects.all().delete()
                Sheet.objects.all().delete()
                Reading.objects.all().delete()
                approve(submit(self.sheet(event_type=event_type, readings={"feed": {"start": 4000, "stop": 4000 + used}}))[0])
                self.assertEqual(query("SELECT feed_m3, feed_steamed_m3 FROM public_data.daily_use"), [(used, steamed)])

    def test_back_to_back_and_test_runs(self):
        approve(submit(self.sheet(engine_runs=[
            {"engine": "Bull", "start": "14:00", "end": "14:30"},
            {"engine": "Bull", "start": "14:30", "end": "15:00", "kind": "test"},
        ]))[0])
        self.assertEqual(query("SELECT hours FROM public_data.engine_run"), [(0.5,), (0.5,)])
        self.assertTrue(LogEntry.objects.filter(text="Bull: test run").exists())

    def test_mistakes_are_refused(self):
        for changes, expected in [
            ({"readings": {"gas": {"start": 5, "stop": 4}}}, "backwards"),
            ({"readings": {"gas": {"start": "30x"}}}, "valid number"),
            ({"engine_runs": [{"engine": "Bill", "start": "10:00", "end": "11:00"}]}, "Unknown engine"),
            ({"engine_runs": [{"engine": "Bull", "start": "11:00", "end": "10:00"}]}, "ends before"),
            ({"engine_runs": [{"engine": "Bull", "start": "11:75", "end": "12:00"}]}, "valid time"),
            ({"date": "2999-01-01"}, "future"),
            ({"date": None}, "missing"),
            ({"crew": []}, "Unknown field"),
            ({"event_type": "Party"}, "Unknown event type"),
            ({"log": [{"time": "10:00", "date": "2026-10-26"}]}, "not on the date"),
            ({"log": ["text"]}, "list of objects"),
            ({"day_number": 40000}, "whole number"),
        ]:
            with self.subTest(expected=expected):
                self.assertIn(expected, " ".join(read_sheet(self.sheet(**changes)).errors))

    def test_evening_run_can_pass_midnight(self):
        run = {"engine": "Bull", "start": "23:30", "end": "00:30"}
        approve(submit(self.sheet(engine_runs=[run]))[0])
        self.assertEqual(
            query("SELECT date, hours FROM public_data.engine_run"), [(date(2026, 10, 24), 1.0)]
        )

    def test_warns_when_readings_do_not_follow_on(self):
        approve(submit(self.sheet())[0])
        following = self.sheet(
            date="2026-10-25", day_number=131, readings={"gas": {"start": "303800", "stop": "304300"}},
            unclear=["Feed start"],
        )
        warnings = " ".join(submit(following)[1])
        for text in ("below 303812.8", "already used", "Unclear on the scan: Feed start"):
            self.assertIn(text, warnings)

    def test_public_views_hold_nothing_personal(self):
        approve(submit(self.sheet(title="Hired by someone"))[0])
        views = [r[0] for r in query("SELECT table_name FROM information_schema.views WHERE table_schema = 'public_data'")]
        self.assertGreaterEqual(len(views), 9)
        text = " ".join(str(query(f"SELECT * FROM public_data.{v}")) for v in views)
        for private in ("Private", "Crown opened", "Hired"):
            self.assertNotIn(private, text)

    def test_admin_pages(self):
        self.client.force_login(User.objects.create_superuser("boss", password="x"))
        draft, _ = submit(self.sheet())
        approve(draft)
        day = OperatingDay.objects.get()
        page = self.client.get(f"/ops/admin/plant/operatingday/{day.pk}/change/")
        self.assertContains(page, "Crown opened full")
        self.assertContains(page, "Gas meter: Reading: 303812.8 m³ (time estimated)")
        for path in (
            "operatingday/add/", f"sheet/{draft.pk}/change/", "series/", "asset/", "eventtype/", "logentry/", "scan/",
        ):
            self.assertEqual(self.client.get(f"/ops/admin/plant/{path}").status_code, 200, path)
