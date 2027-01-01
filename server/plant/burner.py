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


def build(days, runs, burner, steam, pounds_per_kwh, steam_days):
    """`days` are the running days with a full burner record."""
    lit = burner[burner.stop - burner.start >= SHORTEST]
    starts = float(lit.groupby("date").size().reindex(days.index).mean())
    low, high = (start_kwh(s) * pounds_per_kwh * starts * steam_days for s in (PURGE, SEQUENCE))
    return {
        "lit": lit_share(runs, lit, days.index), "starts": starts,
        "year_low": round(low, -1), "year_high": round(high, -1),
        "low_fire": {k: 100 * v / RATED for k, v in LOW_FIRE.items()},
        "low_rate": FULL_INPUT * LOW_FIRE["value"] / RATED / GAS_ENERGY,
        "warm_load": 100 * steam["phases"]["kept_warm"]["rate"] / RATED, "four_load": 100 * steam["phases"]["four"]["rate"] / RATED,
    }
