"""Lambda handlers (one code package with OR-Tools inside).

API (API Gateway HTTP API, IAM-signed) -> api():
    POST /requests  {"day": 5, "text": "..."}   Claude reads the request, Amazon Location finds the
                    address (a new address becomes a new location), job saved in dd_jobs.
                    Status NEW, or NEEDS_REVIEW if the type or the address could not be read.
    POST /changes   {"day": 5, "message": "Carlos is sick..."}  starts the agent in the background
                    (async Lambda call) and answers 202 with a change_id.
    GET /plans/{day}       the saved plan for that day (routes, jobs moved to tomorrow, agent notes)
    GET /changes/{id}      status and note of a morning change

Step Functions dd-plan-day (input {"day": 5}):  matrix() -> solve() -> save()
    matrix  makes sure every job's location has drive times (Amazon Location, only new pairs)
    solve   OR-Tools plan for the day's open jobs and working techs
    save    plan written to dd_plans

agent()  (async, from POST /changes) Claude agent with tools changes the day and re-plans; job
         changes and the new plan are written back to DynamoDB.

Company data (locations.json, matrix.json) lives in S3 and is copied to /tmp/data per call when it
changed. A DynamoDB spend counter stops all model calls past SPEND_CAP_USD.
"""
import json
import os
import time
import uuid
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("DISPATCH_DATA", "/tmp/data")
import boto3  # noqa: E402
from boto3.dynamodb.conditions import Key  # noqa: E402

BUCKET = os.environ.get("BUCKET", "")
JOBS, PLANS = os.environ.get("JOBS_TABLE", "dd_jobs"), os.environ.get("PLANS_TABLE", "dd_plans")
AGENT_FN = os.environ.get("AGENT_FUNCTION", "dd-agent")
DATA = Path(os.environ["DISPATCH_DATA"])
FILES = ["locations.json", "matrix.json"]
s3, ddb, lam = boto3.client("s3"), boto3.resource("dynamodb"), boto3.client("lambda")
_etags = {}


def sync_down():
    """Copy company files from S3 to /tmp/data if they changed since this container last looked."""
    DATA.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        tag = s3.head_object(Bucket=BUCKET, Key=f"company/{f}")["ETag"]
        if _etags.get(f) != tag or not (DATA / f).exists():
            s3.download_file(BUCKET, f"company/{f}", str(DATA / f))
            _etags[f] = tag


def sync_up(f):
    s3.upload_file(str(DATA / f), BUCKET, f"company/{f}")
    _etags[f] = s3.head_object(Bucket=BUCKET, Key=f"company/{f}")["ETag"]


from dispatch import agent as agent_mod, geo, llm, plan, read  # noqa: E402
from dispatch.company import JOB_TYPES, TECHS  # noqa: E402


class DynamoLedger(llm.Ledger):
    KEY = {"day": "__spend__", "job_id": "total"}

    def __init__(self):
        self.cap = float(os.environ.get("SPEND_CAP_USD", "1.00"))
        self.table = ddb.Table(JOBS)

    def total(self):
        item = self.table.get_item(Key=self.KEY).get("Item")
        return float(item["usd"]) if item else 0.0

    def add(self, model, tokens_in, tokens_out, tag=""):
        p_in, p_out = llm.PRICES[model]
        usd = tokens_in / 1e6 * p_in + tokens_out / 1e6 * p_out
        self.table.update_item(Key=self.KEY, UpdateExpression="ADD usd :u, calls :one",
                               ExpressionAttributeValues={":u": Decimal(str(round(usd, 8))), ":one": 1})
        return usd


def dkey(day):
    return f"D{int(day):02d}"


def to_ddb(x):
    return json.loads(json.dumps(x), parse_float=Decimal)


def from_ddb(x):
    return json.loads(json.dumps(x, default=lambda d: int(d) if d == int(d) else float(d)))


def locate_or_add(address):
    """Known location within 200 m, else a new location (its drive times are fetched at planning)."""
    loc = read.locate(address)
    if loc or not address:
        return loc
    pos = read.geocode(address)
    if pos is None:
        return None
    loc = geo.add_location(address, pos[0], pos[1])
    sync_up("locations.json")
    return loc


def day_jobs(day, open_only=True):
    items = ddb.Table(JOBS).query(KeyConditionExpression=Key("day").eq(dkey(day)))["Items"]
    jobs = [from_ddb(i) for i in items]
    return [j for j in jobs if not open_only or j["status"] == "NEW"]


def _http(code, body):
    return {"statusCode": code, "headers": {"content-type": "application/json"}, "body": json.dumps(body, default=str)}


def api(event, context):
    route = event.get("routeKey", "")
    try:
        body = json.loads(event.get("body") or "{}") if event.get("body") else {}
    except json.JSONDecodeError:
        return _http(400, {"error": "body must be JSON"})
    params = event.get("pathParameters") or {}
    if route == "POST /requests":
        text, day = str(body.get("text", "")), body.get("day")
        if not 20 <= len(text) <= 3000 or not isinstance(day, int) or not 1 <= day <= 366:
            return _http(400, {"error": "need day (1-366) and text (20-3000 characters)"})
        sync_down()
        try:
            r, usd = read.read_llm(text, "claude", ledger=DynamoLedger())
        except llm.SpendCapReached:
            r, usd = {"job_type": None, "priority": "normal", "window_start": "08:00", "window_end": "17:00",
                      "address": ""}, 0.0
        loc = locate_or_add(r["address"])
        ok = r["job_type"] is not None and loc is not None
        job = {"day": dkey(day), "job_id": f"{dkey(day)}-W{uuid.uuid4().hex[:6]}", "text": text, "loc_id": loc,
               **{k: r[k] for k in ("job_type", "priority", "window_start", "window_end", "address")},
               "status": "NEW" if ok else "NEEDS_REVIEW", "read_cost_usd": usd, "created_at": int(time.time())}
        ddb.Table(JOBS).put_item(Item=to_ddb(job))
        return _http(201, job)
    if route == "POST /changes":
        msg, day = str(body.get("message", "")), body.get("day")
        if not 5 <= len(msg) <= 2000 or not isinstance(day, int):
            return _http(400, {"error": "need day and message"})
        cid = "C" + uuid.uuid4().hex[:8]
        ddb.Table(PLANS).put_item(Item={"pk": f"CHANGE#{cid}", "day": dkey(day), "message": msg, "status": "RUNNING"})
        lam.invoke(FunctionName=AGENT_FN, InvocationType="Event",
                   Payload=json.dumps({"change_id": cid, "day": day, "message": msg}).encode())
        return _http(202, {"change_id": cid, "status": "RUNNING"})
    if route == "GET /plans/{day}":
        item = ddb.Table(PLANS).get_item(Key={"pk": f"DAY#{dkey(params.get('day', '0'))}"}).get("Item") \
            if str(params.get("day", "")).isdigit() else None
        return _http(200, from_ddb(item)) if item else _http(404, {"error": "no plan for that day"})
    if route == "GET /changes/{id}":
        item = ddb.Table(PLANS).get_item(Key={"pk": f"CHANGE#{params.get('id', '')}"}).get("Item")
        return _http(200, from_ddb(item)) if item else _http(404, {"error": "no such change"})
    return _http(404, {"error": "unknown route"})


def _off(day):
    item = ddb.Table(PLANS).get_item(Key={"pk": f"DAY#{dkey(day)}"}).get("Item") or {}
    return list(item.get("techs_off", []))


def matrix(event, context):
    sync_down()
    paid = geo.extend_matrix()
    if paid:
        sync_up("matrix.json")
    return {"day": event["day"], "new_route_pairs": paid}


def solve(event, context):
    sync_down()
    day, mat = event["day"], geo.matrix()
    jobs = day_jobs(day)
    off = _off(day)
    p = plan.optimise(jobs, mat, techs=[t["tech_id"] for t in TECHS if t["tech_id"] not in off], seconds=10)
    m = plan.simulate(p, [j for j in jobs if j.get("loc_id")], mat)
    return {"day": day, "plan": p, "metrics": m, "techs_off": off}


def save(event, context, note=""):
    item = {"pk": f"DAY#{dkey(event['day'])}", "routes": event["plan"]["routes"], "dropped": event["plan"]["dropped"],
            "metrics": event.get("metrics", {}), "techs_off": event.get("techs_off", []), "planned_at": int(time.time())}
    if note or event.get("note"):
        item["note"] = note or event["note"]
    ddb.Table(PLANS).put_item(Item=to_ddb(item))
    return {"day": event["day"], "scheduled": sum(len(v) for v in item["routes"].values()),
            "moved_to_tomorrow": len(item["dropped"])}


def agent(event, context):
    """Background: run the Claude agent on a morning message, write its changes back."""
    sync_down()
    day, cid, table = event["day"], event["change_id"], ddb.Table(JOBS)
    jobs = day_jobs(day)
    if geo.extend_matrix():  # jobs at new addresses since the last plan
        sync_up("matrix.json")
    state = agent_mod.Day(jobs, geo.matrix(), off=_off(day))

    def locate_new(address):  # a job the agent adds may be at a brand-new address: get its drive times now
        loc = locate_or_add(address)
        if loc and geo.extend_matrix():
            sync_up("matrix.json")
            state.mat = geo.matrix()
        return loc

    state.locate = locate_new
    try:
        out = agent_mod.run(state, event["message"], "claude", ledger=DynamoLedger())
    except llm.SpendCapReached as e:
        ddb.Table(PLANS).update_item(Key={"pk": f"CHANGE#{cid}"}, UpdateExpression="SET #s = :s, note = :n",
                                     ExpressionAttributeNames={"#s": "status"},
                                     ExpressionAttributeValues={":s": "FAILED", ":n": str(e)})
        return {"status": "FAILED"}
    before = {j["job_id"]: j for j in jobs}
    for jid in before:
        if jid not in state.jobs:
            table.update_item(Key={"day": dkey(day), "job_id": jid}, UpdateExpression="SET #s = :s",
                              ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "CANCELLED"})
    for jid, j in state.jobs.items():
        if jid.startswith("NEW-"):
            new = {**j, "day": dkey(day), "job_id": f"{dkey(day)}-A{uuid.uuid4().hex[:6]}", "status": "NEW",
                   "text": event["message"]}
            table.put_item(Item=to_ddb(new))
        elif j != before[jid]:
            table.put_item(Item=to_ddb(j))
    if state.off:
        ddb.Table(PLANS).update_item(Key={"pk": f"DAY#{dkey(day)}"}, UpdateExpression="SET techs_off = :o",
                                     ExpressionAttributeValues={":o": sorted(state.off)})
    if not state.replanned:
        state.replan()
    save({"day": day, "plan": state.plan, "techs_off": sorted(state.off)}, None, note=out["note"])
    ddb.Table(PLANS).update_item(
        Key={"pk": f"CHANGE#{cid}"}, UpdateExpression="SET #s = :s, note = :n, calls = :c, cost_usd = :u",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "DONE", ":n": out["note"], ":c": to_ddb([c[0] for c in out["calls"]]),
                                   ":u": Decimal(str(out["cost_usd"]))})
    return {"status": "DONE", "changes": len(state.changes)}
