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
CORNISH = "Boulton & Watt", "Bull", "90 Inch"  # the rest are the hall engines, which are not told apart
FLOWING = 50  # kg/h. Less than this is a closed valve.
# The open feed tank is usually at 60 to 70°C. Heat in water at 65 and 70°C, cold water at 10°C and steam at 6 bar, in kJ/kg.
# A coil heats it with 40 psi steam, which leaves as water at 141°C.
TANK, HOT_TANK, COLD, STEAM, DRAINED = 272, 293, 42, 2763, 593
TANK_SIZE = 1.54, 0.63, 1.05  # m: length, width, and depth of water
RATED = 3898  # kg/h, the most steam the boiler is rated to make, from and at 100°C
STEAM_ENERGY = (STEAM - TANK) / 3600  # kWh to turn 1 kg of feed water into steam
# The most steam to take the feed from 10 to 70°C, as a share of it: what the coil uses, and what it adds to the tank if it
# drains into it.
MOST_COIL = (HOT_TANK - COLD) / (STEAM - DRAINED)
MOST_ADDED = (HOT_TANK - COLD) / (STEAM - COLD)
LATENT_HEAT = 0.574  # kWh given up by 1 kg of steam at 6 bar as it condenses
GAS_ENERGY = 1.02264 * 39.2 / 3.6  # kWh per m3, as in the public views
STEAM_HEAT = (STEAM - COLD) / 3600  # kWh in 1 kg of steam at 6 bar, more than in cold water
DRAINED_HEAT = (DRAINED - COLD) / 3600  # kWh in 1 kg of water from a 40 psi steam trap, more than in cold water
# kW lost by 1 m2 of the tank at 65°C, in a hall at 18°C: bare side, and open water, where 5 kg evaporates an hour. Both rough.
BARE_HEAT, OPEN_HEAT = 0.55, 3.5
PREHEATED = (TANK - COLD) / (STEAM - COLD)  # steam to heat the feed tank, as a share of the feed
BULL_WARMING = 2  # hours, assumed. It had 4 on 29 November 2025, before a test.

FLOW = """
SELECT r.ts::date AS date, extract(epoch FROM r.ts - r.ts::date)::float8 / 60 AS minute, r.value
FROM (
    SELECT ts AT TIME ZONE 'Europe/London' AS ts, value FROM public_data.reading
    WHERE asset = 'Beel boiler' AND key = 'steam_flow' AND ts >= %s::date AND ts < %s::date + 1
) r ORDER BY r.ts
"""
GAS = "SELECT date, gas_m3 FROM public_data.daily_use WHERE date BETWEEN %s AND %s AND gas_m3 IS NOT NULL"

USES = {"Pipes": "Pipe losses (rough)", "Warming": "Warming engines and pipes"}
# Days with a full day's steam. Small readings are warm-ups and large ones include water pumped round.
WATER = """
SELECT feed_m3 AS feed, softened_m3 AS softened FROM public_data.daily_use
WHERE date >= '2024-11-23' AND event_type <> 'Warm up' AND feed_m3 BETWEEN 3.5 AND 10.5 AND softened_m3 > 0
"""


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


def tank(read, day):
    """Water that returns to the feed tank leaves through the feed meter without passing the softened one.

    It is condensate from Triple and Waddon, and from the tank's own heating coil if that drains into it. The other engines and the traps on the pipes drain to waste.
    """
    waters = read(WATER, ())
    if waters.empty:
        return None
    hours = (day["flow"][-1][0] - day["flow"][0][0]) / 60
    return {
        "extra": 100 * (1 - waters.softened.sum() / waters.feed.sum()), "days": len(waters),
        "most_share": 100 * MOST_ADDED, "most_rate": MOST_COIL * day["total"] / hours,
    }


def build(read, price, hours):
    """What the page shows, or None if the steam readings or the gas for those days are missing."""
    trials = json.loads(TRIALS.read_text(encoding="utf-8"))
    dates = trials[0]["date"], trials[-1]["date"]
    readings, gas = read(FLOW, dates), read(GAS, dates)
    gas = {str(d.date): d.gas_m3 for d in gas.itertuples()}
    days, phases, flows = [], {}, []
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
        flows.append((flow, trial, runs))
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
    rate = {key: phase["rate"] for key, phase in phases.items()}
    for day, parts in zip(days, flows):
        day["energy"] = energy(*parts, rate, day["gas"])
        day["energy"]["lost_share"] = 100 * day["energy"]["lost"] / day["energy"]["gas"]
        day["energy"]["rows"] = [
            {"name": USES.get(name, f"{name} running"), "kwh": kwh, "kg": kg, "share": 100 * kwh / day["energy"]["gas"],
             "pounds": kwh / GAS_ENERGY * price, "running": name not in USES}
            for name, kwh, kg in day["energy"].pop("uses")
        ]
    # Each part on its own, as the difference between two times when only that part changed.
    parts = {
        "standing": rate["kept_warm"],  # the pipes, and the hall engines and Boulton & Watt kept warm
        "pipes": rate["pipes"],
        "hall_engine": (rate["four"] - rate["kept_warm"]) / 4,
        "bw": rate["bw"] - rate["kept_warm"],
        "bull_warm": rate["bull_warm"] - rate["pipes"],
        "bull": rate["bull"] - rate["pipes"],
        "ninety_jacket": rate["jacket_on"] - rate["bull_warm"],
        "ninety": rate["ninety"] - rate["pipes"],
    }
    return {
        "days": days, "phases": phases, "gas_per_kg": gas_per_kg, "parts": parts, "open_kw": OPEN_HEAT, "bare_kw": BARE_HEAT,
        "load": {key: 100 * rate[key] / RATED for key in ("kept_warm", "four", "bull")},
        "fourth": rate["four"] - rate["three"],
        "warm_pounds": rate["kept_warm"] * gas_per_kg * price, "warm_gas": rate["kept_warm"] * gas_per_kg,
        "extra_gas": parts["hall_engine"] * gas_per_kg,
        "drain_pounds": parts["pipes"] * DRAINED_HEAT / STEAM_HEAT * gas_per_kg * price,
        # Steam carries about two thirds of the gas energy, so these allow for what the boiler loses.
        "losses": tank_losses(gas_per_kg * price / STEAM_HEAT, hours),
        "ten_kg_pence": 1000 * gas_per_kg * price,
        "pipe_heat": parts["pipes"] * LATENT_HEAT,
        "efficiency": 100 * STEAM_ENERGY / (gas_per_kg * GAS_ENERGY),
        "tank": tank(read, days[1]),
    }


def energy(flow, trial, runs, rate, gas):
    """Where one day's gas went, in kWh, by sharing out the steam in each minute.

    The pipes come first, then what keeps the other engines warm, and a running engine gets what is left. The feed tank
    pre-heating can't be told from the pipes, so it is an estimate taken out of them. It goes back into the boiler.
    """
    used = np.diff(np.interp(np.arange(1441), flow.at, flow.total))  # kg in each minute
    minute = np.arange(1440)
    pipes, warm = np.full(1440, rate["pipes"]), np.full(1440, rate[trial["warm_rate"]])
    if "others_shut" in trial:
        a, b = map(minutes, trial["others_shut"])
        pipes[a:b] = warm[a:b] = rate["shut"]
    pipe_steam = np.minimum(used, pipes / 60)
    spare = used - pipe_steam
    running = np.zeros(1440, bool)
    groups = {}
    for name, a, b in runs:
        group = name if name in CORNISH else "Hall engines"
        groups[group] = groups.get(group, False) | ((minute >= a) & (minute < b))
        running |= groups[group]
    warming = np.where(running, np.minimum(spare, (warm - pipes) / 60), spare)
    steam = used.sum()
    preheat = min(PREHEATED * steam, pipe_steam.sum())
    at_once = sum(on.astype(int) for on in groups.values())
    engines = {name: float(((spare - warming) * on / np.maximum(at_once, 1)).sum()) for name, on in groups.items()}
    gas = gas * GAS_ENERGY
    heat = {"Pipes": pipe_steam.sum() - preheat, "Warming": warming.sum(), **engines}
    return {
        "gas": gas, "steam": steam * STEAM_HEAT, "preheat": preheat * STEAM_HEAT, "lost": gas - (steam - preheat) * STEAM_HEAT,
        "uses": [[name, float(kg * STEAM_HEAT), float(kg)] for name, kg in heat.items()],
    }


def tank_losses(pounds_per_kwh, hours):
    """What the open, bare feed tank costs in gas."""
    length, width, depth = TANK_SIZE
    top, side = length * width, 2 * (length + width) * depth
    kept = length * width * depth * 1000 * (TANK - COLD) / 3600  # kWh of heat in a full tank
    return {
        "top": top, "side": side, "kw": top * OPEN_HEAT + side * BARE_HEAT, "litres": top * depth * 1000,
        "top_day": top * OPEN_HEAT * hours * pounds_per_kwh, "side_day": side * BARE_HEAT * hours * pounds_per_kwh,
        "day": (top * OPEN_HEAT + side * BARE_HEAT) * hours * pounds_per_kwh, "kg": (top * OPEN_HEAT + side * BARE_HEAT) * 3600 / (STEAM - DRAINED),
        "kept": kept, "kept_pounds": kept * pounds_per_kwh,
    }


def predict(parts, days):
    """Steam for each day, in kg, if everything used steam at the rates measured on the two metered days.

    `days` needs the hours steaming, hall engine-hours, and hours of Boulton & Watt and Bull. Hall engines are warmed
    together, and Bull only when it runs. Boulton & Watt's warming can't be told from the hall engines'.
    """
    return (
        parts["standing"] * days.steaming + parts["hall_engine"] * days.hall + parts["bw"] * days.bw
        + parts["bull"] * days.bull + parts["bull_warm"] * BULL_WARMING * (days.bull > 0)
    )
