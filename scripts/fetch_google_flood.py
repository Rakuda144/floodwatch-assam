"""
Fetch Google Flood Hub data for the two CWC gauges we can use and write
data/google_flood.json for the site.

Gauges (verified CWC stations that exist in Google's network):
  CWC_018-UBDDIB  Sivasagar (Dikhow)
  CWC_016-UBDDIB  Nanglamoraghat (Desang)

Needs env var FLOOD_API_KEY. The key is never printed.
Also builds, for the Flood Hub tab:
  - "assam": severity counts across every modeled gauge in Assam, plus any gauge
    that is above normal.
  - "outlook": a 6-day flow outlook around our four CWC stations, from Google's
    modeled river segments (flow in m3/s as a share of each segment's warning flow).

Output: data/google_flood.json (only written if the core API calls succeeded;
the extra sections are skipped, not fatal, if they fail).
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

# Our four CWC stations (lat, lon) for the outlook.
STATIONS = {
    "Sivasagar": {"river": "Dikhow", "pt": (26.98173611, 94.57904167)},
    "Bihubar": {"river": "Dikhow", "pt": (26.85333333, 94.80055556)},
    "Nanglamoraghat": {"river": "Desang", "pt": (26.98488889, 94.77666667)},
    "Desangpani": {"river": "Desang", "pt": (27.04666667, 94.91222222)},
}
NEAR_KM = 20.0
MAX_WARNING_FLOW = 5000.0  # skip huge rivers (Brahmaputra main stem) in the outlook
ASSAM_LAT = (24.0, 28.3)
ASSAM_LON = (89.6, 96.1)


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


def post_json(path, body):
    r = requests.post(
        BASE + path, json=body, headers={"x-goog-api-key": KEY}, timeout=120
    )
    r.raise_for_status()
    return r.json()


def km(a, b):
    r = 6371.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(h))


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def parse_t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def assam_gauges():
    gauges, token = [], None
    while True:
        body = {
            "regionCode": "IN",
            "pageSize": 50000,
            "includeNonQualityVerified": True,
            "includeGaugesWithoutHydroModel": True,
        }
        if token:
            body["pageToken"] = token
        data = post_json("/gauges:searchGaugesByArea", body)
        gauges += data.get("gauges", [])
        token = data.get("nextPageToken")
        if not token:
            break
    out = []
    for g in gauges:
        loc = g.get("location") or {}
        if "latitude" not in loc or "longitude" not in loc:
            continue
        pt = (float(loc["latitude"]), float(loc["longitude"]))
        if ASSAM_LAT[0] <= pt[0] <= ASSAM_LAT[1] and ASSAM_LON[0] <= pt[1] <= ASSAM_LON[1]:
            out.append({**g, "_pt": pt})
    return out


def build_assam_and_outlook(now):
    gauges = assam_gauges()
    modeled = [g for g in gauges if g.get("hasModel")]
    ids = [g["gaugeId"] for g in modeled]

    statuses = []
    for part in chunks(ids, 200):
        statuses += get_json(
            "/floodStatus:queryLatestFloodStatusByGaugeIds", {"gaugeIds": part}
        ).get("floodStatuses", [])
    by_id = {g["gaugeId"]: g for g in modeled}
    counts, above = {}, []
    for st in statuses:
        sev = st.get("severity", "UNKNOWN")
        if sev in ("UNSPECIFIED", "UNKNOWN"):
            sev = "NO_DATA"
        counts[sev] = counts.get(sev, 0) + 1
        if sev in ("ABOVE_NORMAL", "SEVERE", "EXTREME"):
            g = by_id.get(st.get("gaugeId"), {})
            above.append(
                {
                    "gaugeId": st.get("gaugeId"),
                    "site": g.get("siteName") or None,
                    "river": g.get("river") or None,
                    "source": g.get("source"),
                    "qualityVerified": g.get("qualityVerified"),
                    "severity": sev,
                    "trend": st.get("forecastTrend"),
                    "lat": g["_pt"][0] if g else None,
                    "lon": g["_pt"][1] if g else None,
                }
            )
    assam = {
        "gaugesTotal": len(gauges),
        "gaugesWithModel": len(modeled),
        "severityCounts": counts,
        "aboveNormal": above,
    }

    # Outlook: modeled (non-CWC) segments near each of our stations.
    near = {}
    for name, meta in STATIONS.items():
        for g in modeled:
            if str(g.get("gaugeId", "")).startswith("CWC_"):
                continue
            if km(meta["pt"], g["_pt"]) <= NEAR_KM:
                near.setdefault(g["gaugeId"], []).append(name)
    seg_ids = list(near)
    models = {}
    for part in chunks(seg_ids, 50):
        for m in get_json(
            "/gaugeModels:batchGet", {"names": [f"gaugeModels/{i}" for i in part]}
        ).get("gaugeModels", []):
            models[m["gaugeId"]] = m
    since = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    forecasts = {}
    for part in chunks(seg_ids, 100):
        forecasts.update(
            get_json(
                "/gauges:queryGaugeForecasts", {"gaugeIds": part}, {"issuedTimeStart": since}
            ).get("forecasts", {})
        )

    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    per_station = {n: {} for n in STATIONS}  # station -> day -> [ratios]
    used = {n: 0 for n in STATIONS}
    for gid, names in near.items():
        m = models.get(gid) or {}
        th = m.get("thresholds") or {}
        warn = th.get("warningLevel")
        if (
            m.get("gaugeValueUnit") != "CUBIC_METERS_PER_SECOND"
            or not isinstance(warn, (int, float))
            or warn <= 0
            or warn > MAX_WARNING_FLOW
        ):
            continue
        fl = latest_forecast((forecasts.get(gid) or {}).get("forecasts", []))
        if not fl:
            continue
        for pt in fl["series"]:
            if parse_t(pt["t"]) < today:
                continue
            day = pt["t"][:10]
            for n in names:
                per_station[n].setdefault(day, []).append(pt["v"] / warn * 100.0)
        for n in names:
            used[n] += 1

    stations_out = []
    for name, meta in STATIONS.items():
        days = [
            {"date": d, "maxPct": round(max(v), 1)}
            for d, v in sorted(per_station[name].items())
        ][:6]
        if not days:
            stations_out.append({"station": name, "river": meta["river"], "segments": 0, "days": []})
            continue
        peak = max(days, key=lambda x: x["maxPct"])
        level = "HIGH" if peak["maxPct"] >= 100 else "WATCH" if peak["maxPct"] >= 60 else "LOW"
        stations_out.append(
            {
                "station": name,
                "river": meta["river"],
                "segments": used[name],
                "days": days,
                "peakPct": peak["maxPct"],
                "peakDate": peak["date"],
                "level": level,
            }
        )
    return assam, {"radiusKm": NEAR_KM, "stations": stations_out}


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

    try:
        result["assam"], result["outlook"] = build_assam_and_outlook(datetime.now(timezone.utc))
    except Exception as exc:  # extra sections are optional
        print("Skipping Assam summary and outlook:", type(exc).__name__, str(exc)[:200])
        result["assam"], result["outlook"] = None, None

    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(result, f, indent=1)
    for gid, g in result["gauges"].items():
        n = len(g["forecast"]["series"]) if g["forecast"] else 0
        print(gid, g["severity"], g["trend"], f"forecast points: {n}")
    if result.get("assam"):
        a = result["assam"]
        print("Assam:", a["gaugesTotal"], "gauges,", a["severityCounts"], "above normal:", len(a["aboveNormal"]))
        for st in result["outlook"]["stations"]:
            print("  outlook", st["station"], st.get("level"), st.get("peakPct"), "segments", st["segments"])


if __name__ == "__main__":
    main()
