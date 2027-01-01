"""What the burner's starts cost, and how its lowest output compares with the steam needed, for the page at /analysis/."""

import numpy as np

from .steam import GAS_ENERGY, RATED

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
SHORTEST = 0.5  # minutes. Anything less is a failed start or a break in the record.


def start_kwh(seconds, outside=OUTSIDE):
    """Gas energy to replace the most heat that cold air can carry out of the boiler in this time."""
    return AIR * 1.005 * (HOT - outside) * seconds / 3600 / FIRED


def build(days, burner, steam, pounds_per_kwh, steam_days, terms, solve, spread):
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
    rate = {k: steam["phases"][k]["rate"] for k in ("kept_warm", "four", "bull", "ninety")}
    return {
        "points": [[str(d), int(t.starts), round(t.gas_m3)] for d, t in days.iterrows()],
        "days": len(days), "starts": starts, "correlation": float(days.starts.corr(days.gas_m3)),
        "effect": float(effect), "effect_low": float(effect - 1.96 * error), "effect_high": float(effect + 1.96 * error),
        "pence_low": 100 * low, "pence_high": 100 * high,
        "day_low": low * starts, "day_high": high * starts,
        "year_low": round(low * starts * steam_days, -1), "year_high": round(high * starts * steam_days, -1),
        "colder": 100 * (start_kwh(1, 0) / start_kwh(1, 20) - 1),
        "low_fire": {k: 100 * v / RATED for k, v in LOW_FIRE.items()},
        "gas_lowest": 100 * float((days.gas_m3 / days.burner).min()) * GAS_ENERGY / FULL_INPUT,
        "gas_mean": 100 * float((days.gas_m3 / days.burner).mean()) * GAS_ENERGY / FULL_INPUT,
        "tenth_rate": FULL_INPUT / 10 / GAS_ENERGY, "low_rate": FULL_INPUT * LOW_FIRE["value"] / RATED / GAS_ENERGY, "sequence": SEQUENCE, "purge": PURGE,
        "warm_share": 100 * rate["kept_warm"] / LOW_FIRE["value"],
        "loads": [[name, 100 * rate[key] / RATED] for name, key in (
            ("Hall engines and Boulton & Watt kept warm", "kept_warm"), ("All four hall engines running", "four"),
            ("90 Inch running", "ninety"), ("Bull running", "bull"),
        )],
    }
