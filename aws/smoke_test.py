"""End-to-end test of the deployed pipeline on a fresh day (day 31).

    python aws/smoke_test.py

1. POST /requests x 11: ten real test-day requests (customer wording) + one at a brand-new address
2. start Step Functions dd-plan-day {"day": 31} and wait; GET /plans/31
3. POST /changes: a tech is sick and one job is cancelled; poll GET /changes/{id}; GET /plans/31
4. an unsigned request must get 403
"""
import json
import sys
import time
import urllib.error
import urllib.request

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from deploy import REGION, ROOT, SM_ARN

sys.path.insert(0, str(ROOT))
from dispatch import data_gen, geo  # noqa: E402

URL = (ROOT / "results" / "aws_endpoint.txt").read_text().strip()
creds = boto3.Session().get_credentials()
DAY = int(sys.argv[1]) if len(sys.argv) > 1 else 31


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = AWSRequest(method=method, url=URL + path, data=data, headers={"content-type": "application/json"})
    SigV4Auth(creds, "execute-api", REGION).add_auth(req)
    r = urllib.request.Request(URL + path, data=data, method=method, headers=dict(req.headers))
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def new_address():
    """A real Dallas address that is NOT one of the 80 known customer locations."""
    places = boto3.client("geo-places", region_name=REGION)
    for pos in ([-96.7525, 32.8012], [-96.7301, 32.8420], [-96.8302, 32.7488]):
        it = places.reverse_geocode(QueryPosition=pos, MaxResults=1)["ResultItems"][0]
        here = {"lon": it["Position"][0], "lat": it["Position"][1]}
        if it["PlaceType"] == "PointAddress" and min(geo.haversine_km(l, here) for l in geo.locations()) > 0.3:
            return it["Address"]["Label"].replace(", United States", "")
    raise RuntimeError("no new address found")


if __name__ == "__main__":
    t0 = time.time()
    source = data_gen.load("test")[-1]["jobs"][:10]
    texts = [j["text_natural"] for j in source]
    addr = new_address()
    texts.append(f"Hi, the kitchen sink is completely backed up and won't drain. Afternoon is best. {addr}. Thanks, Dana")
    jobs = []
    for t in texts:
        code, j = call("POST", "/requests", {"day": DAY, "text": t})
        jobs.append(j)
        print(code, j.get("job_id"), j.get("status"), j.get("job_type"), j.get("priority"),
              f"{j.get('window_start')}-{j.get('window_end')}", j.get("loc_id"), "|", (j.get("address") or "")[:40])
    right = sum(a.get("job_type") == b["job_type"] and a.get("priority") == b["priority"]
                and a.get("loc_id") == b["loc_id"] for a, b in zip(jobs, source))
    print(f"read correctly (type, priority, place) vs the known answers: {right}/10; new address -> {jobs[-1].get('loc_id')}")

    sfn = boto3.client("stepfunctions", region_name=REGION)
    ex = sfn.start_execution(stateMachineArn=SM_ARN, input=json.dumps({"day": DAY}))["executionArn"]
    while (st := sfn.describe_execution(executionArn=ex))["status"] == "RUNNING":
        time.sleep(2)
    print("plan-day:", st["status"], st.get("output", "")[:200])
    code, p = call("GET", f"/plans/{DAY}")
    print("GET /plans ->", code, {t: len(s) for t, s in p.get("routes", {}).items()}, "moved:", p.get("dropped"))

    busiest = max(p["routes"], key=lambda t: len(p["routes"][t]))
    name = {"T1": "Maria", "T2": "Carlos", "T3": "Priya", "T4": "James", "T5": "Wei", "T6": "Aisha"}[busiest]
    cancel = next(j for j in jobs[:10] if j.get("status") == "NEW")
    street = " ".join(cancel["address"].split(",")[0].split()[1:])
    msg = f"{name} called in sick today. Also the customer on {street} cancelled."
    code, c = call("POST", "/changes", {"day": DAY, "message": msg})
    print("POST /changes ->", code, c, "|", msg)
    cid = c["change_id"]
    while True:
        code, c = call("GET", f"/changes/{cid}")
        if c.get("status") != "RUNNING" or time.time() - t0 > 400:
            break
        time.sleep(4)
    print("change:", c.get("status"), "| tools:", c.get("calls"), "| cost $", c.get("cost_usd"))
    print("agent note:", c.get("note"))
    code, p2 = call("GET", f"/plans/{DAY}")
    print("after:", {t: len(s) for t, s in p2["routes"].items()}, "off:", p2.get("techs_off"), "moved:", p2.get("dropped"))
    ok = busiest in p2.get("techs_off", []) and not p2["routes"].get(busiest) and \
        all(cancel["job_id"] not in s for s in p2["routes"].values())
    print("sick tech has no jobs and cancelled job is gone:", ok)
    try:
        urllib.request.urlopen(urllib.request.Request(URL + f"/plans/{DAY}"), timeout=10)
        print("UNSIGNED REQUEST ACCEPTED (should not happen)")
    except urllib.error.HTTPError as e:
        print("unsigned request ->", e.code)
    print(f"total {time.time() - t0:.0f} s")
