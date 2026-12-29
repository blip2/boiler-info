#!/usr/bin/env python3
"""Export Grafana dashboards, data sources and alerting config to files.

Only configuration is exported (a few KB over the HTTP API); no boiler data is
read. Needs only the Python standard library, so it can run directly on the Pi:

    ./export-grafana.py
    git diff grafana-config/

Settings (environment variables):
    GRAFANA_URL        default http://localhost:3000
    GRAFANA_TOKEN      service account token with the Admin role, or instead:
    GRAFANA_USER       default admin
    GRAFANA_PASSWORD   prompted for if not set

Secrets are not returned by Grafana, but URLs, names and email addresses are:
check the diff before pushing, as this repo is public.
"""

import base64
import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

URL = os.environ.get("GRAFANA_URL", "http://localhost:3000").rstrip("/")
OUT = Path(__file__).resolve().parent / "grafana-config"

ALERTING = {
    "alert-rules": "/api/v1/provisioning/alert-rules/export?format=yaml",
    "contact-points": "/api/v1/provisioning/contact-points/export?format=yaml",
    "policies": "/api/v1/provisioning/policies/export?format=yaml",
    "mute-timings": "/api/v1/provisioning/mute-timings/export?format=yaml",
}


def auth_header():
    token = os.environ.get("GRAFANA_TOKEN")
    if token:
        return f"Bearer {token}"
    user = os.environ.get("GRAFANA_USER", "admin")
    password = os.environ.get("GRAFANA_PASSWORD")
    if password is None:
        password = getpass.getpass(f"Grafana password for {user}: ")
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def get(path, auth):
    request = urllib.request.Request(URL + path, headers={"Authorization": auth})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode()


def to_json(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "untitled"


def export_dashboards(auth):
    files = {}
    # limit is per page; 5000 is the maximum Grafana allows
    for item in json.loads(get("/api/search?type=dash-db&limit=5000", auth)):
        uid = item["uid"]
        result = json.loads(get(f"/api/dashboards/uid/{urllib.parse.quote(uid)}", auth))
        dashboard = result["dashboard"]
        # These belong to this Grafana instance, and version changes on every save
        dashboard.pop("id", None)
        dashboard.pop("version", None)
        folder = Path("dashboards")
        if item.get("folderTitle"):
            folder /= slug(item["folderTitle"])
        path = folder / f"{slug(item['title'])}.json"
        if path in files:
            path = folder / f"{slug(item['title'])}-{slug(uid)}.json"
        files[path] = to_json(dashboard)
    return files


def export_datasources(auth):
    drop = {"id", "orgId", "typeLogoUrl", "typeName", "readOnly", "version"}
    sources = [
        {k: v for k, v in source.items() if k not in drop}
        for source in json.loads(get("/api/datasources", auth))
    ]
    return {Path("datasources.json"): to_json(sources)}


def export_alerting(auth):
    files = {}
    for name, path in ALERTING.items():
        try:
            files[Path("alerting") / f"{name}.yaml"] = get(path, auth)
        except urllib.error.HTTPError as error:
            # Grafana answers 404 when there is nothing of this kind to export
            if error.code != 404:
                raise
            print(f"skipped {name}: none found")
    return files


def main():
    auth = auth_header()
    try:
        # Fetch everything first, so a failure leaves the previous export alone
        files = {
            **export_dashboards(auth),
            **export_datasources(auth),
            **export_alerting(auth),
        }
    except urllib.error.HTTPError as error:
        sys.exit(f"Grafana returned {error.code} for {error.url}: {error.read().decode()}")
    except urllib.error.URLError as error:
        sys.exit(f"Cannot reach Grafana at {URL}: {error.reason}")

    # Remove files for anything since deleted or renamed in Grafana
    for pattern in ("dashboards/**/*.json", "alerting/*.yaml"):
        for old in OUT.glob(pattern):
            if old.relative_to(OUT) not in files:
                old.unlink()
                print(f"removed {old.relative_to(OUT)}")

    for path, content in files.items():
        target = OUT / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
