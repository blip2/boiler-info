"""What the steam meter showed on 28 and 29 November 2025, for the page at /analysis/.

Those are the only days it can be trusted: its totals are close to the feed water used. On 21 to 23 November it read a
sixth of the feed water or less. steam_trials.json says what the engines were doing, minute by minute. It comes from the labels in
data/data_vis.ipynb and the log sheets, which are more exact than the 5 minutes that engine times are kept to.
"""

import json
from pathlib import Path

import numpy as np

TRIALS = Path(__file__).with_name("steam_trials.json")
LONGEST_GAP = 1.5  # minutes, before the meter counts as off
FLOWING = 50  # kg/h. Less than this is a closed valve.

FLOW = """
SELECT r.ts::date AS date, extract(epoch FROM r.ts - r.ts::date)::float8 / 60 AS minute, r.value
FROM (
    SELECT ts AT TIME ZONE 'Europe/London' AS ts, value FROM public_data.reading
    WHERE asset = 'Beel boiler' AND key = 'steam_flow' AND ts >= %s::date AND ts < %s::date + 1
) r ORDER BY r.ts
"""
GAS = "SELECT date, gas_m3 FROM public_data.daily_use WHERE date BETWEEN %s AND %s AND gas_m3 IS NOT NULL"


def minutes(clock):
    hours, rest = clock.split(":")
    return int(hours) * 60 + int(rest)


class Flow:
    """Steam used on one day, from readings in kg/h."""

    def __init__(self, at, rate):
        self.at, self.rate = np.asarray(at, float), np.asarray(rate, float).clip(min=0)
        lasted = np.append(np.diff(self.at), 0)
        used = self.rate * np.where(lasted <= LONGEST_GAP, lasted, 0) / 60
        self.total = np.append(0, np.cumsum(used)[:-1])

    def kg(self, start=0, stop=1440):
        return float(np.interp(stop, self.at, self.total) - np.interp(start, self.at, self.total))

    def average(self, start, stop):
        return self.kg(start, stop) / (stop - start) * 60


def gaps(runs, start, stop):
    """The times from `start` to `stop` with no engine running."""
    out = []
    for a, b in sorted((a, b) for _, a, b in runs):
        if a > start:
            out.append([start, a])
        start = max(start, b)
    return [*out, [start, stop]] if start < stop else out


def build(read, price):
    """What the page shows, or None if the steam readings or the gas for those days are missing."""
    trials = json.loads(TRIALS.read_text(encoding="utf-8"))
    dates = trials[0]["date"], trials[-1]["date"]
    readings, gas = read(FLOW, dates), read(GAS, dates)
    gas = {str(d.date): d.gas_m3 for d in gas.itertuples()}
    days, phases = [], {}
    for trial in trials:
        day = readings[readings.date.astype(str) == trial["date"]]
        if day.empty or trial["date"] not in gas:
            return None
        flow = Flow(day.minute, day.value)
        runs = [[name, minutes(a), minutes(b)] for name, a, b in trial["runs"]]
        on = np.flatnonzero(flow.rate > FLOWING)
        start, stop = float(flow.at[on[0]]), float(flow.at[on[-1]])
        after = float(flow.at[min(on[-1] + 1, len(flow.at) - 1)])
        if after - stop <= LONGEST_GAP:
            stop = after  # the last flow lasted until the next reading
        idle = gaps(runs, start, stop)
        for phase in trial["phases"]:
            rate = flow.average(minutes(phase["start"]), minutes(phase["stop"]))
            phases[phase["key"]] = {**phase, "date": trial["date"], "rate": rate}
        total = flow.kg()
        days.append({
            "date": trial["date"], "title": trial["title"], "runs": runs, "idle": idle, "total": total, "gas": gas[trial["date"]],
            "idle_share": 100 * sum(flow.kg(a, b) for a, b in idle) / total,
            "first_run": min(a for _, a, _ in runs), "before_share": 100 * flow.kg(stop=min(a for _, a, _ in runs)) / total,
            "events": [[minutes(at), at, text, round(flow.average(minutes(at), minutes(at) + 1))] for at, text in trial["events"]],
            "flow": [[m, round(flow.average(m, m + 1))] for m in range(int(start) - 2, int(stop) + 3)],
        })
    gas_per_kg = sum(d["gas"] for d in days) / sum(d["total"] for d in days)
    for phase in phases.values():
        phase["pounds"] = phase["rate"] * gas_per_kg * price
    warm = (phases["warm"]["rate"] + phases["kept_warm"]["rate"]) / 2
    return {
        "days": days, "phases": phases, "gas_per_kg": gas_per_kg, "warm": warm, "warm_pounds": warm * gas_per_kg * price,
        "warm_gas": warm * gas_per_kg,
        # Hall engines stay warm between runs, so running one adds only the difference.
        "extra_gas": (phases["four"]["rate"] - warm) / 4 * gas_per_kg,
    }
