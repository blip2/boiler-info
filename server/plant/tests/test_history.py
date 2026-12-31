import copy
import io
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import openpyxl
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from plant.models import HistoricDay, MeterReading, OperatingDay, SheetDraft
from plant.sheets import approve, read_sheet, submit

HEAD = ["Date", "Reading", "Description", "Type", "Feed Reading", "Makeup Reading", "Gas (m3)", "Elec Reading (kWh)",
        "Elec Use (kWh)"]


def query(sql):
    with connection.cursor() as c:
        c.execute(sql)
        return c.fetchall()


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
        day = OperatingDay.objects.get(date=date(2024, 3, 30))
        self.assertEqual((day.kind, day.steam_start.hour), ("steam_up", 9))
        power = day.readings.get(meter="electricity", stage="stop")
        self.assertEqual((power.value, power.original_value), (311, 258))
        self.assertEqual(OperatingDay.objects.get(date=date(2026, 6, 15)).end_date, date(2026, 6, 16))
        self.assertEqual(OperatingDay.objects.get(date=date(2024, 7, 9)).source, "workbook")
        self.assertEqual([h.date for h in HistoricDay.objects.all()], [date(2016, 4, 3)])

        MeterReading.objects.filter(day=day, meter="gas", stage="stop").update(value=1)
        again = self.run_import([[datetime(2026, 7, 1), "Start", None, None, None, None, 299000, None]])
        self.assertIn("Added 1 days. 3 were already there.", again)
        self.assertIn("Changed since import, not updated: 2024-03-30 gas stop", again)
        self.assertEqual(day.readings.get(meter="gas", stage="stop").value, 1)

    def test_typed_electricity_and_light_up(self):
        d = datetime
        self.run_import([
            [d(2024, 12, 27), "Start", None, None, None, None, 257706.5, 1510, 0],
            [d(2024, 12, 27), "Light Up", None, None, None, None, 257800, 1510, 0],
            [d(2024, 12, 27), "End", None, "Warm Up", None, None, 257989.2, 1540, 28.1],
        ])
        rows = query("SELECT electricity_kwh, gas_m3 FROM public_data.daily_use WHERE date = '2024-12-27'")
        self.assertEqual(rows[0][0], 28.1)
        self.assertAlmostEqual(rows[0][1], 189.2)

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
    "date": "2026-10-24", "day_number": 131, "kind": "steam_up", "form_version": "V1.7",
    "inspected_by": "A Person",
    "prestart_checks": {"Gas valve open": "yes"},
    "readings": {
        "gas": {"start": "303286.8", "stop": "303812.8"},
        "feed": {"start": 3966.632, "pre_blowdown": 3972.959, "post_blowdown": 3973.586},
    },
    "engine_runs": [
        {"engine": "Triple", "start": "13:00", "end": "16:00"},
        {"engine": "Bull", "start": "1400", "end": "1430"},
    ],
    "burner": [{"on": "09:15", "off": "16:00"}],
    "log": [{"time": "0950", "text": "Crown opened full", "boiler_psi": 100, "line_psi": 38}],
    "crew": [{"role": "Rotative", "name": "B Person", "trainee": True}],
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
        self.assertAlmostEqual(query("SELECT feed_m3 FROM public_data.daily_use")[0][0], 6.954)
        run = day.engine_runs.get(engine__name="Triple")
        self.assertEqual(timezone.localtime(run.start).hour, 13)
        with self.assertRaises(ValidationError):
            approve(draft)

    def test_approval_replaces_spreadsheet_but_keeps_electricity(self):
        day = OperatingDay.objects.create(date=date(2026, 10, 24), source="spreadsheet", description="Steam up")
        for meter, stage, value in [
            ("gas", "start", "303286.8"), ("gas", "stop", "303811.8"), ("electricity", "start", "5"),
        ]:
            MeterReading.objects.create(day=day, meter=meter, stage=stage, value=Decimal(value))
        draft, warnings = submit(self.sheet())
        self.assertTrue(any("gas end is 303812.8" in w for w in warnings), warnings)
        approve(draft)
        day.refresh_from_db()
        self.assertEqual((day.source, day.description), ("paper", "Steam up"))
        self.assertEqual(day.readings.get(meter="gas", stage="stop").value, Decimal("303812.8"))
        self.assertTrue(day.readings.filter(meter="electricity").exists())

    def test_mistakes_are_refused(self):
        for changes, expected in [
            ({"readings": {"gas": {"start": 5, "stop": 4}}}, "backwards"),
            ({"readings": {"gas": {"start": "30x"}}}, "valid number"),
            ({"engine_runs": [{"engine": "Bill", "start": "10:00", "end": "11:00"}]}, "Unknown engine"),
            ({"engine_runs": [{"engine": "Bull", "start": "11:00", "end": "10:00"}]}, "ends before"),
            ({"engine_runs": [{"engine": "Bull", "start": "11:75", "end": "12:00"}]}, "valid time"),
            ({"date": "2999-01-01"}, "future"),
            ({"date": None}, "missing"),
            ({"gass": 1}, "Unknown field"),
            ({"log": ["text"]}, "list of objects"),
            ({"day_number": 40000}, "whole number"),
        ]:
            with self.subTest(expected=expected):
                self.assertIn(expected, " ".join(read_sheet(self.sheet(**changes)).errors))

    def test_evening_run_can_pass_midnight(self):
        run = {"engine": "Bull", "start": "23:30", "end": "00:30"}
        day = approve(submit(self.sheet(engine_runs=[run]))[0])
        self.assertEqual(query("SELECT hours FROM public_data.engine_run"), [(1.0,)])
        self.assertEqual(day.engine_runs.count(), 1)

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
        approve(submit(self.sheet(description="Hired by someone"))[0])
        views = [r[0] for r in query("SELECT table_name FROM information_schema.views WHERE table_schema = 'public_data'")]
        self.assertGreaterEqual(len(views), 11)
        text = " ".join(str(query(f"SELECT * FROM public_data.{v}")) for v in views)
        for private in ("Person", "Private", "Crown", "Hired"):
            self.assertNotIn(private, text)

    def test_admin_pages_and_approval(self):
        user = User.objects.create_superuser("boss", password="x")
        self.client.force_login(user)
        draft, _ = submit(self.sheet())
        page = self.client.get(f"/ops/admin/plant/sheetdraft/{draft.pk}/change/")
        self.assertContains(page, "Nothing found")
        response = self.client.post(
            "/ops/admin/plant/sheetdraft/", {"action": "approve_sheets", "_selected_action": [draft.pk]}, follow=True
        )
        self.assertContains(response, "Approved: Sheet for 24 Oct 2026")
        draft.refresh_from_db()
        self.assertEqual((draft.status, draft.approved_by), (SheetDraft.Status.APPROVED, user))
        day = OperatingDay.objects.get()
        self.assertContains(self.client.get(f"/ops/admin/plant/operatingday/{day.pk}/change/"), "Crown opened full")
        self.assertEqual(self.client.get(f"/ops/admin/plant/sheetdraft/{draft.pk}/change/").status_code, 200)
