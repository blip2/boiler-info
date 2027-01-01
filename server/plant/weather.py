"""Daily mean temperature at the museum, from Open-Meteo. It is free for non-commercial use, with credit."""

import json
from urllib.parse import urlencode
from urllib.request import urlopen

URL = "https://archive-api.open-meteo.com/v1/archive"
MUSEUM = {"latitude": 51.489, "longitude": -0.290}


def fetch(first, last):
    """Return {"2026-10-24": 12.3}. Raises OSError or ValueError if it can't be had."""
    query = urlencode({
        **MUSEUM, "start_date": first, "end_date": last, "daily": "temperature_2m_mean", "timezone": "Europe/London",
    })
    with urlopen(f"{URL}?{query}", timeout=30) as response:
        reply = json.load(response)
    try:
        daily = reply["daily"]
        return {d: t for d, t in zip(daily["time"], daily["temperature_2m_mean"]) if t is not None}
    except (KeyError, TypeError) as e:
        raise ValueError("unexpected reply") from e
