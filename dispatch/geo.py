"""Real places and real drive times from Amazon Location Service.

    python -m dispatch.geo      (run once; results are saved and never fetched again)

1. locations(): 80 random points in Dallas, each snapped to the nearest real street address
   with Amazon Location reverse geocoding (geo-places). Plus the company depot.
2. matrix(): drive time + distance between every pair (81 x 81 = 6,561 pairs) with
   Amazon Location CalculateRouteMatrix (geo-routes, car). Saved to data/matrix.json.
3. straight_line_minutes(): the "no map" guess, used to show what planning without real
   drive times costs.

Free trial (first 3 months): 10,000 route pairs and 20,000 geocodes a month; this uses
6,561 pairs and about 100 geocodes, once.
"""
import json
import math
import os
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DISPATCH_DATA", ROOT / "data"))  # on Lambda: /tmp/data, synced from S3
REGION = os.environ.get("AWS_REGION", "us-east-2")
DEPOT_POS = [-96.8710, 32.7960]  # an industrial area near Irving Blvd; its address comes from reverse geocoding
BOX = {"lat": (32.72, 33.00), "lon": (-96.92, -96.62)}  # central Dallas, ~30 x 30 km
N_LOCATIONS = 80
# routes may use roads inside this box (BOX + ~15 km); "Unbounded" allows only 100 pairs per call
BOUNDS = [BOX["lon"][0] - 0.15, BOX["lat"][0] - 0.15, BOX["lon"][1] + 0.15, BOX["lat"][1] + 0.15]


def locations(n=N_LOCATIONS, seed=11):
    f = DATA / "locations.json"
    if f.exists():
        return json.loads(f.read_text())
    import boto3
    places = boto3.client("geo-places", region_name=REGION)
    rng, out, seen, tries = random.Random(seed), [], set(), 0
    while len(out) < n and tries < 3 * n:
        tries += 1
        pos = [round(rng.uniform(*BOX["lon"]), 5), round(rng.uniform(*BOX["lat"]), 5)]
        items = places.reverse_geocode(QueryPosition=pos, MaxResults=1).get("ResultItems", [])
        if not items or items[0]["PlaceType"] != "PointAddress":
            continue  # landed in a park, lake or highway: skip
        it = items[0]
        label = it["Address"]["Label"].replace(", United States", "")
        if label in seen:
            continue
        seen.add(label)
        out.append({"loc_id": f"L{len(out):02d}", "address": label, "lon": it["Position"][0], "lat": it["Position"][1]})
    d = places.reverse_geocode(QueryPosition=DEPOT_POS, MaxResults=1)["ResultItems"][0]
    depot = {"loc_id": "DEPOT", "address": "Depot: " + d["Address"]["Label"].replace(", United States", ""),
             "lon": d["Position"][0], "lat": d["Position"][1]}
    DATA.mkdir(exist_ok=True)
    allp = [depot] + out
    f.write_text(json.dumps(allp, indent=1))
    print(f"{len(out)} addresses after {tries} reverse-geocode calls")
    return allp


def matrix(chunk=27):
    """{"ids": [...], "minutes": [[...]], "km": [[...]]}, row = from, column = to."""
    f = DATA / "matrix.json"
    if f.exists():
        return json.loads(f.read_text())
    import boto3
    routes = boto3.client("geo-routes", region_name=REGION)
    locs = locations()
    pts = [{"Position": [p["lon"], p["lat"]]} for p in locs]
    n = len(pts)
    minutes = [[None] * n for _ in range(n)]
    km = [[None] * n for _ in range(n)]
    for i0 in range(0, n, chunk):
        r = routes.calculate_route_matrix(Origins=pts[i0:i0 + chunk], Destinations=pts, TravelMode="Car",
                                          RoutingBoundary={"Geometry": {"BoundingBox": BOUNDS}})
        for di, row in enumerate(r["RouteMatrix"]):
            for j, cell in enumerate(row):
                if "Duration" in cell:
                    minutes[i0 + di][j] = round(cell["Duration"] / 60, 2)
                    km[i0 + di][j] = round(cell["Distance"] / 1000, 2)
        print(f"rows {i0}-{min(i0 + chunk, n) - 1} done")
    missing = sum(v is None for row in minutes for v in row)
    assert missing == 0, f"{missing} pairs had no route"
    out = {"ids": [p["loc_id"] for p in locs], "minutes": minutes, "km": km}
    f.write_text(json.dumps(out))
    return out


def add_location(address, lon, lat):
    """A new customer address (AWS intake): add it to the list. extend_matrix() then adds its drive times."""
    locs = locations()
    new = {"loc_id": f"N{len(locs):03d}", "address": address, "lon": lon, "lat": lat}
    (DATA / "locations.json").write_text(json.dumps(locs + [new], indent=1))
    return new["loc_id"]


def extend_matrix(chunk=27):
    """Fetch drive times only for locations not yet in the matrix (rows from them, columns to them).
    Returns how many route pairs were paid for."""
    import boto3
    locs, m = locations(), matrix()
    have = set(m["ids"])
    new = [l for l in locs if l["loc_id"] not in have]
    if not new:
        return 0
    routes = boto3.client("geo-routes", region_name=REGION)
    ids = m["ids"] + [l["loc_id"] for l in new]
    pos = {l["loc_id"]: {"Position": [l["lon"], l["lat"]]} for l in locs}
    n_old, n = len(m["ids"]), len(ids)
    for key in ("minutes", "km"):
        for row in m[key]:
            row.extend([None] * len(new))
        m[key].extend([[None] * n for _ in new])
    paid = 0

    def fill(origins, dests):
        nonlocal paid
        for i0 in range(0, len(origins), chunk):
            o = origins[i0:i0 + chunk]
            r = routes.calculate_route_matrix(Origins=[pos[ids[i]] for i in o], Destinations=[pos[ids[j]] for j in dests],
                                              TravelMode="Car", RoutingBoundary={"Geometry": {"BoundingBox": BOUNDS}})
            paid += len(o) * len(dests)
            for a, row in zip(o, r["RouteMatrix"]):
                for b, cell in zip(dests, row):
                    m["minutes"][a][b] = round(cell["Duration"] / 60, 2) if "Duration" in cell else 999.0
                    m["km"][a][b] = round(cell["Distance"] / 1000, 2) if "Distance" in cell else 999.0

    fill(list(range(n_old, n)), list(range(n)))      # from the new places to everywhere
    fill(list(range(n_old)), list(range(n_old, n)))  # from the old places to the new ones
    m["ids"] = ids
    (DATA / "matrix.json").write_text(json.dumps(m))
    return paid


def haversine_km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def straight_line_minutes(speed_kmh=40):
    """The guess a dispatcher without a map would use: straight-line distance at a flat 40 km/h."""
    locs = locations()
    return {"ids": [p["loc_id"] for p in locs],
            "minutes": [[round(haversine_km(a, b) / speed_kmh * 60, 2) for b in locs] for a in locs]}


if __name__ == "__main__":
    locs = locations()
    m = matrix()
    flat = [v for i, row in enumerate(m["minutes"]) for j, v in enumerate(row) if i != j]
    print(len(locs), "places;", len(flat), "pairs; drive minutes median",
          sorted(flat)[len(flat) // 2], "max", max(flat))
