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
# The open feed tank is usually at 60 to 70°C. Heat in water at 65°C, cold water at 10°C and steam at 6 bar, in kJ/kg.
# A coil heats it with steam from the 40 psi pipes.
TANK, COLD, STEAM = 272, 42, 2763
TANK_SIZE = 1.54, 0.63, 1.05  # m: length, width, and depth of water
RATED = 3898  # kg/h, the most steam the boiler is rated to make, from and at 100°C
STEAM_ENERGY = (STEAM - TANK) / 3600  # kWh to turn 1 kg of feed water into steam
GAS_ENERGY = 1.02264 * 39.2 / 3.6  # kWh per m3, as in the public views
STEAM_HEAT = (STEAM - COLD) / 3600  # kWh in 1 kg of steam at 6 bar, more than in cold water
# kW lost by 1 m2 of the tank at 65°C, in a hall at 18°C: bare side, and open water, where 5 kg evaporates an hour. Both rough.
BARE_HEAT, OPEN_HEAT = 0.55, 3.5
PREHEATED = (TANK - COLD) / (STEAM - COLD)  # steam to heat the feed tank, as a share of the feed
CORNISH_RUN = 0.5  # hours. Bull's usual run on a steam day

FLOW = """
SELECT r.ts::date AS date, extract(epoch FROM r.ts - r.ts::date)::float8 / 60 AS minute, r.value
FROM (
    SELECT ts AT TIME ZONE 'Europe/London' AS ts, value FROM public_data.reading
    WHERE asset = 'Beel boiler' AND key = 'steam_flow' AND ts >= %s::date AND ts < %s::date + 1
) r ORDER BY r.ts
"""
GAS = "SELECT date, gas_m3 FROM public_data.daily_use WHERE date BETWEEN %s AND %s AND gas_m3 IS NOT NULL"

WARMING = "Initial warming"
LOSSES = {"Kept hot": "System losses: pipes, jackets and engines kept hot", "Feed tank": "System losses: feed tank"}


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
        gas = day["energy"]["gas"]
        pounds = lambda kwh: kwh / GAS_ENERGY * price
        rows = [
            {"name": name if name == WARMING else LOSSES.get(name, f"{name} running"), "kwh": kwh, "kg": kg, "share": 100 * kwh / gas, "pounds": pounds(kwh),
             "kind": "warming" if name == WARMING else "losses" if name in LOSSES else "running"}
            for name, kwh, kg in day["energy"].pop("uses")
        ]
        groups = {kind: sum(r["kwh"] for r in rows if r["kind"] == kind) for kind in ("warming", "losses", "running")}
        groups["boiler"] = day["energy"]["lost"]
        day["energy"] |= {
            "rows": rows, "pounds": pounds(gas), "groups": {k: {"kwh": v, "share": 100 * v / gas, "pounds": pounds(v)} for k, v in groups.items()},
        }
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
        "cornish": cornish(flows[1][0], rate, gas_per_kg * price),
        "days": days, "phases": phases, "gas_per_kg": gas_per_kg, "parts": parts,
        "load": {key: 100 * rate[key] / RATED for key in ("kept_warm", "four", "bull")},
        "fourth": rate["four"] - rate["three"],
        "warm_pounds": rate["kept_warm"] * gas_per_kg * price, "warm_gas": rate["kept_warm"] * gas_per_kg,
        "extra_gas": parts["hall_engine"] * gas_per_kg,
        # Steam carries about two thirds of the gas energy, so these allow for what the boiler loses.
        "losses": tank_losses(gas_per_kg * price / STEAM_HEAT, hours),
        "efficiency": 100 * STEAM_ENERGY / (gas_per_kg * GAS_ENERGY),
    }


def cornish(flow, rate, pounds_per_kg):
    """What Bull and the 90 Inch cost for a run of CORNISH_RUN hours, warmed as they were on 29 November 2025.

    Each is warmed in stages, and the steam above what flowed before a stage is taken to be for the engine being opened up.
    On its own, an engine also has to pay for the steam the pipes take for the whole time.
    """
    def extra(start, stop, before):
        start, stop = minutes(start), minutes(stop)
        return max(flow.average(start, stop) - before, 0) * (stop - start) / 60

    def hours(start, stop):
        return (minutes(stop) - minutes(start)) / 60

    gentle = max(rate["bull_warm"] - rate["pipes"], 0)
    jacket = max(rate["jacket_on"] - rate["bull_warm"], 0)
    open_bull = flow.average(minutes("14:55"), minutes("15:30"))  # after it settled
    kg = {
        "Bull": (gentle * hours("11:58", "14:45") + max(open_bull - rate["pipes"] - jacket, 0) * hours("14:45", "16:08"),
                 rate["bull"] - rate["pipes"], hours("11:35", "16:12")),
        "90 Inch": (extra("12:15", "12:42", rate["bull_warm"]) + jacket * hours("12:48", "16:02") + extra("15:36", "16:02", open_bull)
                    + extra("16:48", "17:10", rate["pipes"]), rate["ninety"] - rate["pipes"], hours("12:15", "17:10")),
    }
    rows = []
    def add(name, warming, running, pipes):
        parts = [max(v, 0) * pounds_per_kg for v in (warming, running, pipes)]
        rows.append({"name": name, "warming": parts[0], "running": parts[1], "pipes": parts[2], "total": sum(parts)})
    for name, (warming, running, hot) in kg.items():
        add(f"{name}, added to a steam day", warming, running * CORNISH_RUN, 0)
        add(f"{name} on its own", warming, running * CORNISH_RUN, rate["pipes"] * (hot + CORNISH_RUN))
    add("Both, with no other engines", sum(k[0] for k in kg.values()), sum(k[1] for k in kg.values()) * CORNISH_RUN,
        rate["pipes"] * (hours("11:35", "17:10") + 2 * CORNISH_RUN))
    most = max(r["total"] for r in rows) or 1
    for r in rows:
        r["widths"] = {k: 100 * r[k] / most for k in ("warming", "running", "pipes")}
    return rows


def energy(flow, trial, runs, rate, gas):
    """Where one day's gas went, in kWh, by sharing out the steam in each minute.

    Steam up to the steady rate for keeping everything hot is a system loss: the pipes first, then the engines. Anything above
    that is initial warming if no engine is running, and otherwise goes to the engines that are. The feed tank can't be told
    from the pipes, so its share is an estimate taken out of theirs. The heat that leaves in the feed goes back to the boiler.
    """
    used = np.diff(np.interp(np.arange(1441), flow.at, flow.total))  # kg in each minute
    minute = np.arange(1440)
    pipes = np.full(1440, rate["pipes"])
    warm, steady = np.full(1440, rate[trial["warm_rate"]]), np.full(1440, rate[trial["steady_rate"]])
    if "others_shut" in trial:
        a, b = map(minutes, trial["others_shut"])
        pipes[a:b] = warm[a:b] = steady[a:b] = rate["shut"]
    pipe_steam = np.minimum(used, pipes / 60)
    spare = used - pipe_steam
    running = np.zeros(1440, bool)
    groups = {}
    for name, a, b in runs:
        group = name if name in CORNISH else "Hall engines"
        groups[group] = groups.get(group, False) | ((minute >= a) & (minute < b))
        running |= groups[group]
    kept = np.minimum(spare, (np.where(running, warm, steady) - pipes) / 60)
    warming = np.where(running, 0, spare - kept)
    steam = used.sum()
    tank = tank_kw() * (used > 0).sum() / 60 / STEAM_HEAT
    preheat = min(PREHEATED * steam, pipe_steam.sum() - tank)
    at_once = sum(on.astype(int) for on in groups.values())
    engines = {name: float(((spare - kept) * on / np.maximum(at_once, 1)).sum()) for name, on in groups.items()}
    gas = gas * GAS_ENERGY
    heat = {
        WARMING: warming.sum(), "Kept hot": pipe_steam.sum() + kept.sum() - preheat - tank, "Feed tank": tank, **engines,
    }
    return {
        "gas": gas, "steam": steam * STEAM_HEAT, "preheat": preheat * STEAM_HEAT, "lost": gas - (steam - preheat) * STEAM_HEAT,
        "uses": [[name, float(kg * STEAM_HEAT), float(kg)] for name, kg in heat.items()],
    }


def tank_kw():
    """Heat lost by the open, bare feed tank."""
    length, width, depth = TANK_SIZE
    return length * width * OPEN_HEAT + 2 * (length + width) * depth * BARE_HEAT


def tank_losses(pounds_per_kwh, hours):
    """What the feed tank's losses cost in gas."""
    length, width, depth = TANK_SIZE
    top, side = length * width, 2 * (length + width) * depth
    kept = top * depth * 1000 * (TANK - COLD) / 3600  # kWh of heat in a full tank
    return {
        "top": top, "side": side, "kw": tank_kw(), "litres": top * depth * 1000, "day": tank_kw() * hours * pounds_per_kwh,
        "top_day": top * OPEN_HEAT * hours * pounds_per_kwh, "side_day": side * BARE_HEAT * hours * pounds_per_kwh,
        "kept": kept, "kept_pounds": kept * pounds_per_kwh,
    }
