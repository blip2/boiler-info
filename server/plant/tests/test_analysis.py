import io
import json
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from plant import analysis, burner, steam, weather
from plant.models import EventType, OperatingDay, Series
from plant.readings import store

# The gas that the made-up days use, in m3.
FIXED, ENGINE_HOUR, HOUR_OPEN, DEGREE = 300, 15, 25, -5
START = date(2025, 1, 4)


class Folder:
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        settings = override_settings(ANALYSIS_ROOT=self.folder)
        settings.enable()
        self.addCleanup(settings.disable)

    def build(self, **fetched):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("plant.weather.fetch", **fetched):
            call_command("build_analysis", stdout=out, stderr=err)
        return err.getvalue()


class AnalysisTests(Folder, TestCase):
    def setUp(self):
        super().setUp()
        call_command("load_tariffs", stdout=io.StringIO())
        self.series = {(s.asset.name, s.key): s.pk for s in Series.objects.select_related("asset")}
        self.temperatures = {}
        self.meter = 1000.0

    def put(self, asset, key, day, points):
        midnight = timezone.make_aware(datetime.combine(day, datetime.min.time()))
        store([(self.series[asset, key], midnight + timedelta(hours=h), v, 0) for h, v in points])

    def add_day(self, day, kind="Steam up", runs=(), temperature=10, gas=None):
        """`runs` are (engine, start, stop) in hours. The burner is lit for longer while engines run."""
        self.temperatures[day.isoformat()] = temperature
        OperatingDay.objects.create(date=day, event_type=EventType.objects.get(name=kind))
        hours = sum(b - a for _, a, b in runs)
        length = max((b for *_, b in runs), default=0) - min((a for _, a, _ in runs), default=0)
        if gas is None:
            gas = FIXED + ENGINE_HOUR * hours + HOUR_OPEN * length + DEGREE * temperature
        self.put("Gas meter", "volume", day, [(9, self.meter), (17, self.meter + gas)])
        self.meter += gas + 5
        for name, a, b in runs:
            self.put(name, "running", day, [(a, 1), (b, 0)])
        return gas

    def add_record(self, days=24):
        random = np.random.default_rng(3)
        for i in range(days):
            start, stop = 11, 14 + int(random.integers(0, 5)) / 2
            runs = [("Triple", start, stop)] + [
                (name, 12, 12.5 + int(random.integers(0, 4)) / 2) for name in ("Bull", "Waddon", "Dancers End")
            ]
            self.add_day(START + timedelta(days=7 * i), runs=runs, temperature=int(random.integers(0, 20)))

    def test_finds_what_each_part_uses(self):
        self.add_record()
        page = analysis.build(self.temperatures)
        np.testing.assert_allclose(page["model"]["effects"], [FIXED, ENGINE_HOUR, HOUR_OPEN, DEGREE], atol=0.01)
        typical = page["typical_day"]
        self.assertAlmostEqual(typical["total"], typical["base"] + typical["open"] + typical["engines"])
        self.assertIsNone(page["within"])  # no burner record

    def test_which_days_count(self):
        self.add_record()
        later = START + timedelta(days=300)
        self.add_day(later, "Warm up", gas=400)
        self.add_day(later + timedelta(days=1), "Test or inspection", [("Bull", 11, 12)])
        self.add_day(later + timedelta(days=2), gas=500)
        self.add_day(later + timedelta(days=3), "Hire event", [("Bull", 18, 19)])
        page = analysis.build(self.temperatures)
        self.assertEqual(page["model"]["days"], 25)
        self.assertEqual(page["missing"], [later + timedelta(days=2)])

    def test_burner_time_follows_engines(self):
        """Gas is made to follow the engines exactly, so the second method must find it."""
        self.add_record()
        days = {}
        for r in analysis.read(analysis.RUNS).itertuples():
            days.setdefault(r.date, []).append((r.start, r.stop))
        gas = dict(analysis.read(analysis.DAYS)[["date", "gas_m3"]].itertuples(index=False))
        for day, runs in days.items():
            # Lit for a tenth of the time, and a sixth more for each engine, at about 100 m3 an hour.
            slots = [60 * 9 + 30 * i for i in range(16)]
            lit = [3 + 5 * sum(a < s + 30 and b > s for a, b in runs) for s in slots]
            rest = gas[day] / 100 * 60 - sum(lit)
            points = [(5 + m / 60, 1) for m in range(int(rest))] + [(5 + rest / 60, 0)]
            for s, minutes in zip(slots, lit):
                points += [((s + m) / 60, 1) for m in range(minutes)] + [((s + minutes) / 60, 0)]
            self.put("Beel boiler", "burner", day, points)
        within = analysis.build(self.temperatures)["within"]
        self.assertAlmostEqual(within["value"], 100 * 5 / 30, delta=0.5)

    def test_writes_page_and_keeps_it_when_weather_fails(self):
        self.add_record()
        self.build(return_value=self.temperatures)
        page = (self.folder / "index.html").read_text()
        self.assertIn("about", page)
        self.assertIn("Sat 4 Jan 2025", page)
        self.assertTrue((self.folder / "plotly-basic.min.js").exists())
        self.assertIn("saved", self.build(side_effect=OSError("down")))
        self.assertEqual(json.loads((self.folder / "weather.json").read_text()), self.temperatures)

    def test_steam_trials(self):
        """A steady 600 kg/h with no engine running and 1,200 with any."""
        self.add_record()
        for i in range(24):
            self.put("Beel boiler", "burner", START + timedelta(days=7 * i),
                     [(9, 1), (9 + 1 / 60, 1), (9 + 2 / 60, 0)])
        self.assertIsNone(analysis.build(self.temperatures)["steam"])
        for trial in json.loads(steam.TRIALS.read_text()):
            runs = [(steam.minutes(a), steam.minutes(b)) for _, a, b in trial["runs"]]
            day = date.fromisoformat(trial["date"])
            first = steam.minutes(trial["events"][0][0])
            last = max(b for _, b in runs) + 30
            self.put("Beel boiler", "steam_flow", day, [
                (m / 60, 1200 if any(a <= m < b for a, b in runs) else 600) for m in range(first, last)
            ] + [(last / 60, 0)])
            self.add_day(day, "Test or inspection", gas=400)
        page = analysis.build(self.temperatures)
        result = page["steam"]
        self.assertAlmostEqual(result["parts"]["standing"], 600)
        self.assertAlmostEqual(result["parts"]["bull"], 600)
        self.assertAlmostEqual(result["phases"]["four"]["rate"], 1200)
        self.assertAlmostEqual(result["extra_gas"], 150 * result["gas_per_kg"])
        for day in result["days"]:
            energy = day["energy"]
            uses = sum(u["kwh"] for u in energy["rows"])
            self.assertAlmostEqual(energy["lost"] + uses, energy["gas"])
            self.assertAlmostEqual(sum(g["share"] for g in energy["groups"].values()), 100)
            self.assertAlmostEqual(energy["groups"]["warming"]["kwh"], 0)  # never above the steady rate
            self.assertAlmostEqual(energy["preheat"] + uses, energy["steam"])
            self.assertAlmostEqual(energy["steam"], day["total"] * steam.STEAM_HEAT)
        # Bull ran for 15 minutes at 600 kg/h more than the pipes take.
        self.assertAlmostEqual([u["kg"] for u in result["days"][1]["energy"]["rows"] if u["name"] == "Bull running"][0], 150, delta=5)
        bull = result["cornish"]["engines"]["Bull"]
        self.assertAlmostEqual(bull["running"], 600 * result["gas_per_kg"] * page["price"])
        self.assertAlmostEqual(bull["warming"], 0)
        second = result["days"][1]
        running = (15 + 22) * 20  # kg
        self.assertAlmostEqual(second["idle_share"], 100 * (1 - running / second["total"]), places=1)
        self.build(return_value=self.temperatures)
        text = (self.folder / "index.html").read_text()
        self.assertIn("Energy balance", text)
        self.assertIn("Cover and insulate the feed tank", text)

    def test_burner_starts(self):
        """Each day's burner is lit for its gas at 100 m3 an hour, in a different number of starts."""
        self.add_record()
        days, _, _, _ = analysis.load(self.temperatures)
        runs = pd.DataFrame([{"date": day, "engine": "Triple", "start": 600, "stop": 660} for day in days.index])
        rows = []
        for i, (day, d) in enumerate(days.iterrows()):
            lit = d.gas_m3 / 100 * 60 / (5 + i % 7)
            rows += [{"date": day, "start": 600 + n * 60, "stop": 600 + n * 60 + lit} for n in range(5 + i % 7)]
            rows.append({"date": day, "start": 1400, "stop": 1400.1})  # a failed start
        phases = {k: {"rate": r} for k, r in (("kept_warm", 325), ("four", 900), ("bull", 1400), ("ninety", 1300))}
        result = burner.build(days, runs, pd.DataFrame(rows), {"phases": phases}, 0.06, 25)
        self.assertAlmostEqual(result["starts"], np.mean([5 + i % 7 for i in range(len(days))]))
        self.assertAlmostEqual(result["warm_load"], 100 * 325 / steam.RATED)
        self.assertEqual([name for name, _ in result["lit"]], ["1 or 2 hall engines"])
        self.assertLess(result["year_low"], result["year_high"])

    def test_year_includes_gas_between_days(self):
        self.add_record()
        year = analysis.build(self.temperatures)["year"]
        self.assertAlmostEqual(year["between"]["gas"], 5 * 23)
        self.assertAlmostEqual(year["boiler"]["gas"] + year["between"]["gas"], self.meter - 1000 - 5)

    def test_warm_up_goes_with_the_days_after_it(self):
        gas = [self.add_day(START + timedelta(days=n), kind, gas=amount) for n, kind, amount in (
            (0, "Warm up", 100), (1, "Steam up", 500), (2, "Steam up", 400),
            (3, "Warm up", 80), (4, "Hire event", 300), (20, "Test or inspection", 50),
        )]
        found = analysis.operations(0.5)
        self.assertEqual([o["kind"] for o in found], ["weekend", "event", "other"])
        self.assertEqual([round(o["gas"]) for o in found], [1000, 380, 50])
        self.assertAlmostEqual(found[0]["pounds"], 500)
        self.assertEqual(sum(gas), 1430)
        self.assertEqual(analysis.typical_operation(found, 0.5, lambda o: o["kind"] == "event")["count"], 1)

    def test_seasons(self):
        for month, gas in ((1, 600), (7, 480)):
            for n in range(5):
                self.add_day(date(2025, month, 1 + 7 * n), gas=gas)
        self.add_day(date(2025, 7, 30), "Hire event", gas=100)  # only steam days count
        found = analysis.seasons(0.5)
        self.assertAlmostEqual(found["winter"]["pounds"], 300)
        self.assertAlmostEqual(found["more"], 60)
        self.assertAlmostEqual(found["percent"], 25)

    def test_bull_cost_comes_from_days_without_it(self):
        random = np.random.default_rng(5)
        for i in range(30):
            stop, outside, bull = 14 + random.integers(0, 5) / 2, int(random.integers(0, 20)), i % 5 > 0
            waddon = 12.5 + random.integers(0, 4) / 2
            self.add_day(START + timedelta(days=7 * i), temperature=outside, gas=300 + 15 * (stop - 11 + waddon - 12) + 20 * (stop - 11) - 5 * outside + 60 * bull,
                         runs=[("Triple", 11, stop), ("Waddon", 12, waddon)] + ([("Bull", 12, 12.5)] if bull else []))
        bull = analysis.build(self.temperatures)["bull"]
        self.assertAlmostEqual(bull["value"], 60, places=3)
        self.assertEqual([bull["without"], bull["without_steam"], bull["hours"]], [6, 6, 0.5])

    def test_too_little_data_leaves_the_page_alone(self):
        (self.folder / "index.html").write_text("old")
        self.add_record(5)
        with self.assertRaisesMessage(CommandError, "Only 5 days"):
            self.build(return_value=self.temperatures)
        self.assertEqual((self.folder / "index.html").read_text(), "old")

    def test_no_records_at_all(self):
        with self.assertRaisesMessage(CommandError, "Only 0 days"):
            self.build(side_effect=OSError("down"))


class SteamTests(SimpleTestCase):
    def test_time_with_the_meter_off_counts_as_nothing(self):
        flow = steam.Flow([0, 1, 2, 62, 63], [60, 60, 60, 60, 0])
        self.assertAlmostEqual(flow.kg(), 3)
        self.assertAlmostEqual(flow.average(0, 2), 60)

    def test_gaps_between_overlapping_runs(self):
        runs = [["A", 10, 30], ["B", 20, 25], ["C", 40, 50]]
        self.assertEqual(steam.gaps(runs, 0, 60), [[0, 10], [30, 40], [50, 60]])


class WeatherTests(SimpleTestCase):
    def reply(self, contents):
        return mock.patch("plant.weather.urlopen", return_value=io.BytesIO(json.dumps(contents).encode()))

    def test_days_without_a_temperature_are_left_out(self):
        with self.reply({"daily": {"time": ["2026-10-24", "2026-10-25"], "temperature_2m_mean": [12.3, None]}}):
            self.assertEqual(weather.fetch("2026-10-24", "2026-10-25"), {"2026-10-24": 12.3})

    def test_unexpected_reply(self):
        with self.reply({"error": True}), self.assertRaises(ValueError):
            weather.fetch("2026-10-24", "2026-10-25")
