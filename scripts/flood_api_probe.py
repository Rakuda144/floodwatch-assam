"""
Flood Forecasting API probe for Assam Flood Monitor.

Read-only, one-off. It answers four questions:
  1. Which Google flood gauges exist in Assam (and how many have a model)?
  2. Which of them are near our four CWC stations
     (Sivasagar, Bihubar, Nanglamoraghat, Desangpani)?
  3. For those, what units do the models use (meters or m3/s) and what are
     the warning/danger thresholds?
  4. What do the latest flood status and forecasts look like?

The API key is read from the FLOOD_API_KEY environment variable and sent in the
x-goog-api-key header (standard for Google APIs; the Flood Forecasting reference
pages do not state how to pass it, so if you get 401/403, try the key= query
parameter instead). The key is never printed.

Request shapes for gaugeModels:batchGet and gauges:queryGaugeForecasts are NOT
verified against the docs. Any error is printed and saved so we can adjust.
"""

import json
import math
import os
import sys

import requests

BASE = "https://floodforecasting.googleapis.com/v1"
KEY = os.environ.get("FLOOD_API_KEY")

# Station coordinates from the CWC gauge list.
STATIONS = {
    "Sivasagar (Dikhow)": (26.98173611, 94.57904167),
    "Bihubar (Dikhow)": (26.85333333, 94.80055556),
    "Nanglamoraghat (Desang)": (26.98488889, 94.77666667),
    "Desangpani (Desang)": (27.04666667, 94.91222222),
}
NEAR_KM = 20.0

# Rough bounding box around Assam, used to filter the all-India gauge list.
ASSAM_LAT = (24.0, 28.3)
ASSAM_LON = (89.6, 96.1)


def km(a, b):
    """Haversine distance in km between (lat, lon) pairs."""
    r = 6371.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = p2 - p1
    dl = math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def call(method, path, **kw):
    try:
        r = requests.request(
            method, BASE + path, headers={"x-goog-api-key": KEY}, timeout=60, **kw
        )
    except requests.RequestException as exc:
        return None, f"network error: {type(exc).__name__}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}: {r.text[:600]}"
    try:
        return r.json(), None
    except ValueError:
        return None, "HTTP 200 but body was not JSON"


def search_india():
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
        data, err = call("POST", "/gauges:searchGaugesByArea", json=body)
        if err:
            return gauges, err
        gauges += data.get("gauges", [])
        token = data.get("nextPageToken")
        if not token:
            return gauges, None


def loc(g):
    p = g.get("location") or {}
    if "latitude" in p and "longitude" in p:
        return float(p["latitude"]), float(p["longitude"])
    return None


def in_assam(pt):
    return pt and ASSAM_LAT[0] <= pt[0] <= ASSAM_LAT[1] and ASSAM_LON[0] <= pt[1] <= ASSAM_LON[1]


def nearest_station(pt):
    name, d = min(((n, km(pt, c)) for n, c in STATIONS.items()), key=lambda x: x[1])
    return name, d


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def main():
    if not KEY:
        sys.exit("FLOOD_API_KEY is not set")

    out = {"errors": []}

    gauges, err = search_india()
    if err:
        out["errors"].append({"step": "searchGaugesByArea", "error": err})
        print("searchGaugesByArea failed:", err)
        json.dump(out, open("probe_output.json", "w"), indent=2)
        sys.exit(1)

    print(f"Gauges returned for India: {len(gauges)}")

    assam = []
    for g in gauges:
        pt = loc(g)
        if in_assam(pt):
            name, d = nearest_station(pt)
            assam.append(
                {
                    "gaugeId": g.get("gaugeId"),
                    "siteName": g.get("siteName"),
                    "river": g.get("river"),
                    "source": g.get("source"),
                    "qualityVerified": g.get("qualityVerified"),
                    "hasModel": g.get("hasModel"),
                    "lat": pt[0],
                    "lon": pt[1],
                    "nearestStation": name,
                    "nearestKm": round(d, 1),
                }
            )
    assam.sort(key=lambda x: x["nearestKm"])
    out["assam_gauge_count"] = len(assam)
    out["assam_with_model"] = sum(1 for g in assam if g["hasModel"])
    out["assam_gauges"] = assam
    print(f"Gauges inside the Assam box: {len(assam)} (with model: {out['assam_with_model']})")

    near = [g for g in assam if g["nearestKm"] <= NEAR_KM]
    out["near_our_stations"] = near
    print(f"\nWithin {NEAR_KM:.0f} km of our four stations: {len(near)}")
    for g in near:
        print(
            f"  {g['gaugeId']}  {g['siteName']} / {g['river']}  src={g['source']} "
            f"verified={g['qualityVerified']} model={g['hasModel']} "
            f"-> {g['nearestStation']} {g['nearestKm']} km"
        )

    # Models: units and thresholds for the nearby gauges.
    near_ids = [g["gaugeId"] for g in near if g["hasModel"]]
    if near_ids:
        data, err = call(
            "GET", "/gaugeModels:batchGet", params={"names": [f"gaugeModels/{i}" for i in near_ids]}
        )
        if err:
            out["errors"].append({"step": "gaugeModels:batchGet", "error": err})
            print("\ngaugeModels:batchGet failed:", err)
        else:
            out["near_models"] = data
            print("\nModels (units and thresholds):")
            for m in data.get("gaugeModels", []):
                print(" ", m.get("gaugeId"), m.get("gaugeValueUnit"), m.get("thresholds"))

    # Latest flood status for every Assam gauge with a model.
    model_ids = [g["gaugeId"] for g in assam if g["hasModel"]]
    statuses = []
    for part in chunks(model_ids, 200):
        data, err = call(
            "GET", "/floodStatus:queryLatestFloodStatusByGaugeIds", params={"gaugeIds": part}
        )
        if err:
            out["errors"].append({"step": "queryLatestFloodStatusByGaugeIds", "error": err})
            print("\nfloodStatus failed:", err)
            break
        statuses += data.get("floodStatuses", [])
    if statuses:
        counts = {}
        for s in statuses:
            counts[s.get("severity", "UNSPECIFIED")] = counts.get(s.get("severity", "UNSPECIFIED"), 0) + 1
        out["status_counts"] = counts
        out["near_statuses"] = [s for s in statuses if s.get("gaugeId") in set(near_ids)]
        print("\nSeverity across Assam gauges:", counts)
        for s in out["near_statuses"]:
            print(
                " ", s.get("gaugeId"), s.get("severity"), s.get("forecastTrend"),
                "issued", s.get("issuedTime"),
            )

    # Forecasts for the nearby gauges.
    if near_ids:
        data, err = call("GET", "/gauges:queryGaugeForecasts", params={"gaugeIds": near_ids})
        if err:
            out["errors"].append({"step": "gauges:queryGaugeForecasts", "error": err})
            print("\nqueryGaugeForecasts failed:", err)
        else:
            out["near_forecasts"] = data
            print("\nForecasts received for:", list((data.get("forecasts") or data).keys())[:10])

    json.dump(out, open("probe_output.json", "w"), indent=2)
    print("\nSaved probe_output.json")


if __name__ == "__main__":
    main()
