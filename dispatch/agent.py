"""The dispatcher's assistant: reads a morning message, changes the day with tools, re-plans.

Example message: "Carlos called in sick. The Ferndale Rd water heater is flooding now, make it an
emergency." The agent looks up jobs and techs, calls the change tools, then replan() (OR-Tools),
and writes a short note for the dispatcher.

The tools check everything and fail loudly (unknown tech id, unknown job id, bad time), returning
an error message the model can read and fix; they never guess. The agent cannot touch the routes
directly: only OR-Tools builds routes.
"""
import copy
import json
import os
import urllib.request

from . import llm, plan
from .company import JOB_TYPES, PRIORITIES, PRIORITY_HELP, SHIFT, TECHS, hhmm, minutes
from .read import locate

MODELS = {"gpt": "gpt-4o-mini", "claude": "us.anthropic.claude-haiku-4-5-20251001-v1:0"}
MAX_TURNS = 10

SYSTEM = """You are the assistant of a field-service dispatcher. Before the day starts, the dispatcher
tells you about changes (sick technicians, cancellations, new jobs, urgency or time changes).
Use the tools to make exactly the changes asked for, nothing else. Find jobs with find_jobs (search by
street name or customer detail); never guess a job id. Times are 24-hour HH:MM within 08:00-17:00.
When all changes are made, call replan once, then reply with a short note (max 80 words) to the
dispatcher: what you changed and what the new plan means (for example jobs moved to tomorrow).
If nothing needs to change, make no changes and say so.

Rules for times (when the technician may ARRIVE): "morning" = 08:00-12:00; "afternoon", "after noon",
"after lunch" = 12:00-17:00; "after X" = X to 17:00; "before X" = 08:00 to X; "between A and B" = A to B;
"ASAP", "now", "home all day", "today" with no time = 08:00-17:00. Never invent an end time.
Priority: """ + PRIORITY_HELP + """.
Every change tool echoes the job it changed: check it is the job the dispatcher meant. If a search finds
nothing, try a shorter search (one street word); never use a job id from a different search."""

TOOLS = [
    ("find_jobs", "Search today's jobs. Returns job_id, address, job_type, priority, window and assigned tech.",
     {"query": {"type": "string", "description": "words from the address or job type; empty returns all jobs"}}, []),
    ("list_techs", "List technicians with their id, name, skills and whether they are working today.", {}, []),
    ("set_tech_unavailable", "Mark a technician as not working today (all day).",
     {"tech_id": {"type": "string", "description": "technician id from list_techs"}}, ["tech_id"]),
    ("cancel_job", "Remove a job from today.", {"job_id": {"type": "string"}}, ["job_id"]),
    ("set_priority", "Change a job's priority.",
     {"job_id": {"type": "string"}, "priority": {"type": "string", "enum": PRIORITIES}}, ["job_id", "priority"]),
    ("set_window", "Change when the technician may arrive.",
     {"job_id": {"type": "string"}, "start": {"type": "string", "description": "HH:MM"},
      "end": {"type": "string", "description": "HH:MM"}}, ["job_id", "start", "end"]),
    ("add_job", "Add a new job for today.",
     {"address": {"type": "string", "description": "street address as given"},
      "job_type": {"type": "string", "enum": list(JOB_TYPES)},
      "priority": {"type": "string", "enum": PRIORITIES},
      "start": {"type": "string", "description": "HH:MM, earliest arrival"},
      "end": {"type": "string", "description": "HH:MM, latest arrival"}},
     ["address", "job_type", "priority", "start", "end"]),
    ("replan", "Rebuild today's routes with the optimiser after your changes. Returns the new plan summary.", {}, []),
]


class Day:
    """Today's jobs, who is working, and the current plan. All changes go through these methods."""

    def __init__(self, jobs, mat, seconds=3, off=(), locate_fn=locate):
        self.jobs = {j["job_id"]: copy.deepcopy(j) for j in jobs}
        self.mat, self.seconds = mat, seconds
        self.off, self.changes, self.added = set(off), [], 0
        self.locate = locate_fn  # local: known locations only; AWS: may add a new location
        self.plan = plan.optimise(list(self.jobs.values()), mat, seconds=seconds,
                                  techs=[t["tech_id"] for t in TECHS if t["tech_id"] not in self.off])
        self.replanned = False

    def _assigned(self):
        return {jid: t for t, stops in self.plan["routes"].items() for jid in stops}

    def find_jobs(self, query=""):
        words = [w for w in query.lower().split() if len(w) > 1]
        who = self._assigned()
        hits = [j for j in self.jobs.values()
                if all(w in (j["address"] + " " + j["job_type"]).lower() for w in words)]
        if not hits:
            return {"jobs": [], "note": f"no job matches {query!r}. Try one word of the street name."}
        return {"jobs": [{"job_id": j["job_id"], "address": j["address"], "job_type": j["job_type"],
                          "priority": j["priority"], "window": f"{j['window_start']}-{j['window_end']}",
                          "tech": who.get(j["job_id"], "not scheduled")} for j in hits[:40]]}

    def list_techs(self):
        return {"techs": [{**t, "working": t["tech_id"] not in self.off} for t in TECHS]}

    @staticmethod
    def _echo(j):
        return {"ok": True, "changed": {"job_id": j["job_id"], "address": j["address"], "job_type": j["job_type"],
                                        "priority": j["priority"], "window": f"{j['window_start']}-{j['window_end']}"}}

    def _job(self, job_id):
        if job_id not in self.jobs:
            raise ValueError(f"no job {job_id!r} today. Use find_jobs to get the right job_id.")
        return self.jobs[job_id]

    def set_tech_unavailable(self, tech_id):
        if tech_id not in {t["tech_id"] for t in TECHS}:
            raise ValueError(f"no tech {tech_id!r}. Use list_techs; ids look like T1..T6.")
        self.off.add(tech_id)
        self.changes.append(("tech_off", tech_id))
        return {"ok": True, "working": [t["tech_id"] for t in TECHS if t["tech_id"] not in self.off]}

    def cancel_job(self, job_id):
        j = self._job(job_id)
        del self.jobs[job_id]
        self.changes.append(("cancel", job_id))
        return {**self._echo(j), "cancelled": True}

    def set_priority(self, job_id, priority):
        if priority not in PRIORITIES:
            raise ValueError(f"priority must be one of {PRIORITIES}")
        j = self._job(job_id)
        j["priority"] = priority
        self.changes.append(("priority", job_id, priority))
        return self._echo(j)

    @staticmethod
    def _times(start, end):
        s, e = minutes(start), minutes(end)
        if not (SHIFT[0] <= s < e <= SHIFT[1]):
            raise ValueError("window must be inside 08:00-17:00 and start before end")
        return hhmm(s), hhmm(e)

    def set_window(self, job_id, start, end):
        j = self._job(job_id)
        j["window_start"], j["window_end"] = self._times(start, end)
        self.changes.append(("window", job_id, j["window_start"], j["window_end"]))
        return self._echo(j)

    def add_job(self, address, job_type, priority, start, end):
        if job_type not in JOB_TYPES or priority not in PRIORITIES:
            raise ValueError("unknown job_type or priority")
        loc = self.locate(address)
        if loc is None:
            raise ValueError(f"address {address!r} not found on the map; ask the dispatcher to check it")
        s, e = self._times(start, end)
        self.added += 1
        jid = f"NEW-{self.added}"
        self.jobs[jid] = {"job_id": jid, "loc_id": loc, "address": address, "job_type": job_type,
                          "priority": priority, "window_start": s, "window_end": e}
        self.changes.append(("add", loc, job_type, priority, s, e))
        return self._echo(self.jobs[jid])

    def replan(self):
        techs = [t["tech_id"] for t in TECHS if t["tech_id"] not in self.off]
        before = self._assigned()
        self.plan = plan.optimise(list(self.jobs.values()), self.mat, techs=techs, seconds=self.seconds)
        self.replanned = True
        after = self._assigned()
        return {"scheduled": len(after), "jobs_today": len(self.jobs),
                "moved_to_tomorrow": [{"job_id": j, "priority": self.jobs[j]["priority"]} for j in self.plan["dropped"]],
                "reassigned": sum(1 for j in after if j in before and before[j] != after[j]),
                "per_tech": {t: len(s) for t, s in self.plan["routes"].items()}}

    def run_tool(self, name, args):
        try:
            return getattr(self, name)(**(args or {}))
        except (ValueError, TypeError, KeyError) as e:
            return {"error": str(e)}


def _openai(model, msgs, tools, ledger):
    body = {"model": model, "temperature": 0, "max_tokens": 600, "messages": msgs, "tools": tools}
    req = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    usd = ledger.add(model, d["usage"]["prompt_tokens"], d["usage"]["completion_tokens"], "agent")
    return d["choices"][0]["message"], usd


def run(day, message, which="claude", ledger=None):
    """Returns {"note", "calls": [(tool, args, result)], "cost_usd"}; the Day object holds the new state."""
    ledger = ledger or llm.Ledger()
    model, cost, calls, note = MODELS[which], 0.0, [], ""
    schema = lambda props, req: {"type": "object", "properties": props, "required": req}
    if which == "gpt":
        tools = [{"type": "function", "function": {"name": n, "description": d, "parameters": schema(p, r)}}
                 for n, d, p, r in TOOLS]
        msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": message}]
        for _ in range(MAX_TURNS):
            ledger.check()
            m, usd = _openai(model, msgs, tools, ledger)
            cost += usd
            msgs.append({k: v for k, v in m.items() if k in ("role", "content", "tool_calls")})
            if not m.get("tool_calls"):
                note = m.get("content") or ""
                break
            for tc in m["tool_calls"]:
                args = json.loads(tc["function"]["arguments"] or "{}")
                res = day.run_tool(tc["function"]["name"], args)
                calls.append((tc["function"]["name"], args, res))
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(res)})
    else:
        import boto3
        from botocore.config import Config
        br = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-2"),
                          config=Config(retries={"max_attempts": 10, "mode": "adaptive"}, read_timeout=120))
        cfg = {"tools": [{"toolSpec": {"name": n, "description": d, "inputSchema": {"json": schema(p, r)}}}
                         for n, d, p, r in TOOLS]}
        msgs = [{"role": "user", "content": [{"text": message}]}]
        for _ in range(MAX_TURNS):
            ledger.check()
            r = br.converse(modelId=model, system=[{"text": SYSTEM}], messages=msgs, toolConfig=cfg,
                            inferenceConfig={"maxTokens": 600, "temperature": 0})
            cost += ledger.add(model, r["usage"]["inputTokens"], r["usage"]["outputTokens"], "agent")
            out = r["output"]["message"]
            msgs.append(out)
            uses = [c["toolUse"] for c in out["content"] if "toolUse" in c]
            if r["stopReason"] != "tool_use" or not uses:
                note = "".join(c.get("text", "") for c in out["content"])
                break
            results = []
            for u in uses:
                res = day.run_tool(u["name"], u.get("input") or {})
                calls.append((u["name"], u.get("input"), res))
                results.append({"toolResult": {"toolUseId": u["toolUseId"], "content": [{"json": res}]}})
            msgs.append({"role": "user", "content": results})
    return {"note": note.strip(), "calls": calls, "cost_usd": round(cost, 6)}
