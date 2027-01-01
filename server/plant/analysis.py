"""How much gas the engines use, worked out from the public views for the page at /analysis/.

Separate estimates are made, and each is a check on the others:

- Between days: gas metered each day against engine hours, the length of the running day and the weather.
- Within days: gas each half hour against the engines running then and in the hour before. The meter is only
  read at the start and end, so the day's gas is shared out by burner time.
- The steam meter on two days in November 2025. See steam.py.
"""

import numpy as np
import pandas as pd
from django.db import connection, transaction

from . import burner as burner_starts
from . import steam as steam_meter

# Engine times were not recorded regularly before this.
FIRST_DAY = "2024-11-23"
# Engines may be turned on these days, but not in the way they are for visitors.
NOT_RUNNING_DAYS = ["Warm up", "Test or inspection"]
LEAST_DAYS = 20
# A burner record that gives a rate outside this (m3 an hour) has parts missing.
BURNER_RATE = 80, 140
# Half hours compared, in minutes after midnight, and how many earlier ones can affect each.
SLOTS = range(11 * 60, 16 * 60, 30)
EARLIER = 2
TERMS = ["hours", "length", "temperature"]
STEAMING_HOURS = 7  # on a usual steam day, from opening the crown valve to the last engine stopping

DAYS = """
SELECT u.date, u.event_type, u.gas_m3, u.gas_cost
FROM public_data.daily_use u JOIN public_data.operating_day d ON d.day_id = u.day_id
WHERE u.date >= %s AND u.gas_m3 IS NOT NULL AND coalesce(d.end_date, d.date) = d.date
ORDER BY u.date
"""
# Times are minutes after midnight at the start of the operating day.
RUNS = """
SELECT date, engine, hours::float8 AS hours,
       extract(epoch FROM (started AT TIME ZONE 'Europe/London') - date)::float8 / 60 AS start,
       extract(epoch FROM (ended AT TIME ZONE 'Europe/London') - date)::float8 / 60 AS stop
FROM public_data.engine_run WHERE date >= %s AND hours > 0
ORDER BY started, engine
"""
BURNER = """
SELECT date, extract(epoch FROM ts - date)::float8 / 60 AS start,
       extract(epoch FROM until - date)::float8 / 60 AS stop
FROM (
    SELECT ts AT TIME ZONE 'Europe/London' AS ts, until AT TIME ZONE 'Europe/London' AS until,
           ((ts - interval '4 hours') AT TIME ZONE 'Europe/London')::date AS date
    FROM public_data.state
    WHERE asset = 'Beel boiler' AND key = 'burner' AND "on" AND seconds > 0 AND ts >= %s
) s ORDER BY ts
"""

TARIFF = """
SELECT unit_rate::float8, vat_percent::float8, pounds_per_kwh::float8 FROM public_data.tariff
WHERE fuel = 'gas' AND valid_from <= %s ORDER BY valid_from DESC LIMIT 1
"""
YEAR = """
SELECT event_type, gas_m3, other_gas_m3 FROM public_data.daily_use
WHERE date > %s::date - 365 AND date <= %s::date
"""
CARBON = 0.183  # kg of CO2e for each kWh of gas, from the UK government's conversion factors


class NotEnoughData(Exception):
    pass


def read(sql, values=(FIRST_DAY,)):
    with transaction.atomic(), connection.cursor() as c:
        c.execute("SET LOCAL jit = off")  # as for Grafana's login: compiling takes longer than running
        c.execute(sql, values)
        return pd.DataFrame(c.fetchall(), columns=[d.name for d in c.description])


def join_up(burner):
    """The burner is recorded at least once a minute. Join these into one row for each time it was lit."""
    new = (burner.date != burner.date.shift()) | (burner.start - burner.stop.shift() > 0.01)
    return burner.groupby(new.cumsum()).agg(date=("date", "first"), start=("start", "first"), stop=("stop", "last"))


def overlap(periods, start, length=30):
    """Minutes of the periods that fall in the time from `start`."""
    return float((periods.stop.clip(upper=start + length) - periods.start.clip(lower=start)).clip(lower=0).sum())


def load(temperatures):
    """Return (running days, engine runs, burner times, dates with gas but no engine times)."""
    days, runs, burner = read(DAYS).set_index("date"), read(RUNS), join_up(read(BURNER))
    by_day = runs.groupby("date")
    days["hours"] = by_day.hours.sum()
    days["length"] = (by_day.stop.max() - by_day.start.min()) / 60
    days["temperature"] = pd.Series(temperatures, dtype=float).reindex([str(d) for d in days.index]).values
    days["burner"] = (burner.stop - burner.start).groupby(burner.date).sum() / 60
    days = days[~days.event_type.isin(NOT_RUNNING_DAYS)]
    # Short runs for a special purpose use little gas, so their engine times are not missed.
    missing = days.index[days.hours.isna() & (days.gas_m3 > 250)]
    return days[days.hours.notna()], runs, burner, list(missing)


def solve(x, y):
    return np.linalg.lstsq(x, y, rcond=None)[0]


def spread(x, y, groups, times=2000):
    """How much the answer moves if the record had held different weekends: resample whole groups of rows.

    Days close together share their weather and timetable, so treating each row as separate evidence
    would make the answer look surer than it is.
    """
    random = np.random.default_rng(1)  # the same data always gives the same page
    rows = [np.flatnonzero(groups == g) for g in pd.unique(groups)]
    picks = (np.concatenate([rows[i] for i in random.integers(0, len(rows), len(rows))]) for _ in range(times))
    return np.cov([solve(x[p], y[p]) for p in picks], rowvar=False)


def between_days(days):
    fitted = days.dropna(subset=["temperature"])
    if len(fitted) < LEAST_DAYS:
        raise NotEnoughData(f"Only {len(fitted)} days have gas, engine times and a temperature")
    x = np.column_stack([np.ones(len(fitted)), fitted[TERMS].astype(float)])
    y = fitted.gas_m3.to_numpy(float)
    months = np.array([f"{d:%Y-%m}" for d in fitted.index])
    effects = solve(x, y)
    left = y - x @ effects
    return {
        "effects": effects, "covariance": spread(x, y, months), "days": len(fitted),
        "explained": 1 - left.var() / y.var(), "typical_error": left.std(),
    }


def within_days(days, runs, burner):
    """Gas for each engine-hour, and its standard error, or None if too few days have a full burner record."""
    rows = []
    for day, d in days[days.event_type == "Steam up"].iterrows():
        if not BURNER_RATE[0] <= d.gas_m3 / d.burner <= BURNER_RATE[1]:
            continue
        lit, ran = burner[burner.date == day], runs[runs.date == day]
        for slot in SLOTS:
            engines = [overlap(ran, slot - 30 * n) / 30 for n in range(EARLIER + 1)]
            rows.append([day, slot, overlap(lit, slot) / (d.burner * 60) * d.gas_m3 * 2, *engines])
    table = pd.DataFrame(rows, columns=["day", "slot", "gas", *range(EARLIER + 1)])
    if table.day.nunique() < LEAST_DAYS:
        return None
    # Take away what is usual for the day and for the time of day, so neither can explain the result.
    values = table.drop(columns=["day", "slot"])
    values = values - values.groupby(table.day).transform("mean") - values.groupby(table.slot).transform("mean") + values.mean()
    x, y = values.drop(columns="gas").to_numpy(), values.gas.to_numpy()
    covariance = spread(x, y, table.day.to_numpy(), 1000)
    return {"effect": solve(x, y).sum(), "error": float(np.sqrt(covariance.sum())), "days": table.day.nunique()}


def year_use(last, price):
    """Where the last year's gas went: everything through the meter, not only the boiler's."""
    table = read(YEAR, (last, last)).fillna({"gas_m3": 0, "other_gas_m3": 0})
    other = table.event_type.isin(NOT_RUNNING_DAYS)
    parts = {"running": table.gas_m3[~other].sum(), "warm_ups": table.gas_m3[other].sum(), "between": table.other_gas_m3.sum()}
    parts["total"] = sum(parts.values())
    return {k: {"gas": float(v), "pounds": float(v) * price, "share": 100 * float(v) / parts["total"]} for k, v in parts.items()} | {
        "running_days": int((~other).sum()), "warm_up_days": int(other.sum()),
    }


def span(value, error):
    """A value with its 95% range."""
    return {"value": float(value), "low": float(value - 1.96 * error), "high": float(value + 1.96 * error)}


def build(temperatures):
    """Everything the page shows."""
    days, runs, burner, missing = load(temperatures)
    model = between_days(days)
    effects, errors = model["effects"], np.sqrt(np.diag(model["covariance"]))
    steam, events = days[days.event_type == "Steam up"], days[days.event_type != "Steam up"]
    price = float((days.gas_cost / days.gas_m3).dropna().iloc[-1])
    typical = {t: float(steam[t].median()) for t in TERMS}

    def parts(label, group):
        hours, length = float(group.hours.median()), float(group.length.median())
        engines, open_ = hours * effects[1], length * effects[2]
        base = effects[0] + typical["temperature"] * effects[3]
        return {
            "label": label, "hours": hours, "length": length, "base": base, "open": open_, "engines": engines,
            "engines_cost": engines * price, "total": base + open_ + engines, "cost": (base + open_ + engines) * price,
        }

    examples = [parts("Typical steam day", steam), parts("Busiest steam days", steam.nlargest(5, "hours"))]
    if len(events) >= 3:
        examples.insert(0, parts("Typical hire or special event", events))

    def one_day(date, d):
        ran, lit = runs[runs.date == date], burner[burner.date == date]
        return {
            "date": str(date), "label": f"{date:%a} {date.day} {date:%b %Y}", "type": d.event_type or "Not given",
            "gas": round(d.gas_m3, 1), "cost": None if pd.isna(d.gas_cost) else round(d.gas_cost, 2),
            "hours": round(d.hours, 2), "length": round(d.length, 2),
            "temperature": None if pd.isna(d.temperature) else d.temperature,
            "runs": [[r.engine, round(r.start), round(r.stop)] for r in ran.itertuples()],
            "burner": [[round(b.start, 1), round(b.stop, 1)] for b in lit.itertuples()],
        }

    within = within_days(days, runs, burner)
    steam_data = steam_meter.build(read, price, STEAMING_HOURS)
    last_year = steam.index > days.index[-1] - pd.Timedelta(days=365)
    full = days[(days.gas_m3 / days.burner).between(*BURNER_RATE)]
    tariff = read(TARIFF, (days.index[-1],)).iloc[0]
    year = year_use(days.index[-1], price)
    main = next(e for e in examples if e["label"] == "Typical steam day")
    result = {
        "days": [one_day(date, d) for date, d in days.iterrows()],
        "first": days.index[0], "last": days.index[-1], "missing": missing, "price": price,
        "typical": typical, "typical_day": main, "examples": examples, "steam_days_a_year": int(last_year.sum()),
        "per_engine_hour": span(effects[1], errors[1]), "per_hour_open": span(effects[2], errors[2]),
        "per_degree_colder": float(-effects[3]), "pence": 100 * price, "tariff": tariff.to_dict(), "tariff_pence": 100 * float(tariff.pounds_per_kwh),
        "pounds_per_degree": float(-effects[3]) * price, "cold_day": float(-effects[3]) * price * 20,
        "year": year, "hour_pounds": price * float(effects[1]), "open_pounds": price * float(effects[2]),
        "efficiency_point": steam_data and round(year["running"]["pounds"] / (steam_data["efficiency"] + 1), -1), "carbon": round(main["total"] * steam_meter.GAS_ENERGY * CARBON, -1),
        "burner": steam_data and burner_starts.build(
            full, burner, steam_data, float(tariff.pounds_per_kwh), int(last_year.sum()), TERMS, solve, spread),
        "engine_share": 100 * main["engines"] / main["total"],
        "within": within and span(within["effect"], within["error"]), "within_days": within and within["days"],
        "steaming_hours": STEAMING_HOURS,
        "tank_year": steam_data and steam_data["losses"]["day"] * int(last_year.sum()),
        "half_hour_year": steam_data and steam_data["warm_pounds"] / 2 * int(last_year.sum()),
        "steam": steam_data,
        "model": {
            "effects": effects.tolist(), "covariance": model["covariance"].tolist(), "days": model["days"],
            "explained": 100 * model["explained"], "typical_error": float(model["typical_error"]),
        },
        # The sliders stop at what has been recorded.
        "limits": {t: [float(days[t].min()), float(days[t].max())] for t in TERMS},
        "engines_at_once": [float((days.hours / days.length).min()), float((days.hours / days.length).max())],
    }
    if steam_data:
        rows = [("Cover and insulate the feed tank", result["tank_year"], ""), ("Warm up for half an hour less", result["half_hour_year"], "")]
        if result["burner"]:
            b = result["burner"]
            rows += [("Burner: no cycling", b["year_high"], f"£{b['year_low']:.0f} to £{b['year_high']:.0f}"), ("Burner: each point of efficiency", result["efficiency_point"], "")]
        most = max(value for _, value, _ in rows)
        result["savings"] = [{"name": n, "width": 100 * v / most, "label": label or f"£{v:.0f}"} for n, v, label in rows]
    return result
