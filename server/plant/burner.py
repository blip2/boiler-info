"""What the burner's starts cost, and how its lowest output compares with the steam needed, for the page at /analysis/."""

import numpy as np

from .steam import CORNISH, GAS_ENERGY, RATED

# Steam the burner makes at low fire, kg/h. Worked out from the steam meter and the pressure on 28 and 29 November 2025, over 20
# firings. It stayed the same whatever the pressure until the burner was let modulate. The range is for how much heat the boiler
# stores: 35 to 55 kWh for each bar.
LOW_FIRE = {"value": 1300, "low": 1150, "high": 1450}
# Seconds from the start of the sequence to the flame, from the damper signal at about 600 starts. The controller's timed purge is 36 s.
SEQUENCE, PURGE = 145, 36
AIR = 1.2  # kg/s at full fire, for a boiler rated at 3,898 kg/h of steam. The purge is taken to be at this rate.
HOT, OUTSIDE = 155, 12  # °C: the boiler water, which is the hottest the air can leave, and a usual day
FIRED = 0.8  # share of the gas energy that reaches the water while the burner is lit, to put the heat back
FULL_INPUT = RATED * 2257 / 3600 / FIRED  # kW of gas at the boiler's full rating
STEP = 5  # minutes
LIT_GROUPS = ["No engine", "1 or 2 hall engines", "3 or 4 hall engines", "Boulton & Watt", "Bull"]
SHORTEST = 0.5  # minutes. Anything less is a failed start or a break in the record.


def start_kwh(seconds, outside=OUTSIDE):
    """Gas energy to replace the most heat that cold air can carry out of the boiler in this time."""
    return AIR * 1.005 * (HOT - outside) * seconds / 3600 / FIRED


def lit_share(runs, burner, dates):
    """How much of the time the burner is lit, by what is running, in steps of STEP minutes through each day's running."""
    found = {}
    for day in dates:
        ran, lit = runs[runs.date == day], burner[burner.date == day]
        for start in np.arange(ran.start.min(), ran.stop.max() - STEP, STEP):
            middle = start + STEP / 2
            names = set(ran.engine[(ran.start <= middle) & (ran.stop > middle)])
            hall = len(names - set(CORNISH))
            group = ("Bull" if "Bull" in names else None if "90 Inch" in names else "Boulton & Watt" if "Boulton & Watt" in names
                     else "No engine" if not hall else "1 or 2 hall engines" if hall < 3 else "3 or 4 hall engines")
            share = (lit.stop.clip(upper=start + STEP) - lit.start.clip(lower=start)).clip(lower=0).sum() / STEP
            found.setdefault(group, []).append(share)
    return [[g, 100 * float(np.mean(found[g]))] for g in LIT_GROUPS if g in found]


def build(days, runs, burner, steam, pounds_per_kwh, steam_days, terms, solve, spread):
    """`days` are the running days with a full burner record."""
    lit = burner[burner.stop - burner.start >= SHORTEST]
    days = days.assign(starts=lit.groupby("date").size()).dropna(subset=["starts", "temperature"])
    if len(days) < 20:
        return None
    x = np.column_stack([np.ones(len(days)), days[[*terms, "starts"]].astype(float)])
    months = np.array([f"{d:%Y-%m}" for d in days.index])
    gas = days.gas_m3.to_numpy(float)
    effect, error = solve(x, gas)[-1], np.sqrt(spread(x, gas, months)[-1, -1])
    low, high = (start_kwh(s) * pounds_per_kwh for s in (PURGE, SEQUENCE))
    starts = float(days.starts.mean())
    rate = {k: steam["phases"][k]["rate"] for k in ("kept_warm", "four")}
    # Without Bull the burner is left on low fire nearly all day, so the gas meter shows what low fire uses.
    big = set(runs.date[runs.engine.isin(["Bull", "90 Inch"])])
    low_days = days[[d not in big for d in days.index]]
    low_gas = low_days.gas_m3 / low_days.burner
    return {
        "lit": lit_share(runs, lit, days.index), "low_days": len(low_days),
        "low_gas": float(low_gas.median()) if len(low_days) else None,
        "low_gas_share": 100 * float(low_gas.median()) * GAS_ENERGY / FULL_INPUT if len(low_days) else None,
        "points": [[str(d), int(t.starts), round(t.gas_m3)] for d, t in days.iterrows()],
        "days": len(days), "starts": starts, "correlation": float(days.starts.corr(days.gas_m3)),
        "effect": float(effect), "effect_low": float(effect - 1.96 * error), "effect_high": float(effect + 1.96 * error),
        "pence_low": 100 * low, "pence_high": 100 * high,
        "day_low": low * starts, "day_high": high * starts,
        "year_low": round(low * starts * steam_days, -1), "year_high": round(high * starts * steam_days, -1),
        "colder": 100 * (start_kwh(1, 0) / start_kwh(1, 20) - 1),
        "low_fire": {k: 100 * v / RATED for k, v in LOW_FIRE.items()},
        "tenth_rate": FULL_INPUT / 10 / GAS_ENERGY, "sequence": SEQUENCE, "purge": PURGE,
        "warm_share": 100 * rate["kept_warm"] / LOW_FIRE["value"],
        "warm_load": 100 * rate["kept_warm"] / RATED, "four_load": 100 * rate["four"] / RATED,
    }
