"""
Fetch Google Flood Hub data for the two CWC gauges we can use and write
data/google_flood.json for the site.

Gauges (verified CWC stations that exist in Google's network):
  CWC_018-UBDDIB  Sivasagar (Dikhow)
  CWC_016-UBDDIB  Nanglamoraghat (Desang)

Needs env var FLOOD_API_KEY. The key is never printed.
Output: data/google_flood.json (only written if the API calls succeeded).
"""
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

BASE = "https://floodforecasting.googleapis.com/v1"
KEY = os.environ.get("FLOOD_API_KEY")
OUT = os.environ.get("OUT_PATH", "data/google_flood.json")

GAUGES = {
    "CWC_018-UBDDIB": {"station": "Sivasagar", "river": "Dikhow"},
    "CWC_016-UBDDIB": {"station": "Nanglamoraghat", "river": "Desang"},
}


def call(path, params):
    r = requests.get(
        BASE + path, params=params, headers={"x-goog-api-key": KEY}, timeout=60
    )
    return r


def get_json(path, params, optional_params=None):
    r = call(path, {**params, **(optional_params or {})})
    if r.status_code == 400 and optional_params:
        r = call(path, params)  # retry without the optional filter
    r.raise_for_status()
    return r.json()


def clean_series(forecast):
    """Return [{'t': iso, 'v': float}] skipping NaN gaps."""
    out = []
    for x in forecast.get("forecastRanges", []):
        v = x.get("value")
        if isinstance(v, (int, float)) and not math.isnan(v):
            out.append({"t": x["forecastStartTime"], "v": round(v, 3)})
    return out


def latest_forecast(forecasts):
    """Most recently issued forecast that has real (non-NaN) values."""
    for f in sorted(forecasts, key=lambda f: f["issuedTime"], reverse=True):
        s = clean_series(f)
        if s:
            return {"issued": f["issuedTime"], "series": s}
    return None


def main():
    if not KEY:
        sys.exit("FLOOD_API_KEY is not set")
    ids = list(GAUGES)

    models = get_json(
        "/gaugeModels:batchGet", {"names": [f"gaugeModels/{i}" for i in ids]}
    ).get("gaugeModels", [])
    status = get_json(
        "/floodStatus:queryLatestFloodStatusByGaugeIds", {"gaugeIds": ids}
    ).get("floodStatuses", [])
    since = (datetime.now(timezone.utc) - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fc = get_json(
        "/gauges:queryGaugeForecasts", {"gaugeIds": ids}, {"issuedTimeStart": since}
    ).get("forecasts", {})

    by_model = {m["gaugeId"]: m for m in models}
    by_status = {s["gaugeId"]: s for s in status}

    result = {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": "Forecast: Google Flood Hub (CC BY 4.0). Not an official warning.",
        "gauges": {},
    }
    for gid, meta in GAUGES.items():
        m = by_model.get(gid, {})
        s = by_status.get(gid, {})
        result["gauges"][gid] = {
            **meta,
            "unit": m.get("gaugeValueUnit"),
            "thresholds": m.get("thresholds"),
            "severity": s.get("severity", "UNKNOWN"),
            "trend": s.get("forecastTrend"),  # may be missing
            "status_issued": s.get("issuedTime"),
            "forecast": latest_forecast(fc.get(gid, {}).get("forecasts", [])),
        }

    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(result, f, indent=1)
    for gid, g in result["gauges"].items():
        n = len(g["forecast"]["series"]) if g["forecast"] else 0
        print(gid, g["severity"], g["trend"], f"forecast points: {n}")


if __name__ == "__main__":
    main()
