"""Rewrite every template request in natural customer language with Amazon Nova Pro.

    python scripts/rewrite_requests.py     -> adds "text_natural" to each job in data/days.json

Why: the keyword rules were written by the same person who wrote the templates, so template
text flatters them. Nova (a third model family, not one of the readers) rewrites each request
the way a customer might text it. The address and the availability words must be copied exactly
(an early version let Nova rephrase times and it sometimes lost them); if they aren't after 2 tries,
the job keeps its template text and is flagged (rewrite_ok = false). The problem wording, urgency
wording and sentence order are what change, which is where keyword rules are fragile.
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dispatch import llm
from dispatch.geo import DATA

MODEL = "us.amazon.nova-pro-v1:0"  # Nova Lite dropped the times or changed urgency too often
SYSTEM = "You rewrite home-repair service requests so they sound like real customers wrote them."
PROMPT = """Rewrite this request the way the customer would really write a text message or email to a
repair company. Change the wording and sentence order; you may describe the problem in your own words.
You MUST keep:
- the street address exactly as written, character for character: {address}
- the availability words exactly as written, character for character: "{window}"
- what is broken (same problem)
- the urgency level, which is: {urgency}. Do not make it more or less urgent.
Do not add new facts (no new times, names, prices or problems). Return only the rewritten message.

Request: {text}"""


URGENCY = {"emergency": "an emergency, danger or damage is happening right now",
           "high": "they want it done today, but there is no danger",
           "normal": "not urgent (do not say urgent, ASAP or today-only)"}


def rewrite(job):
    if job.get("text_natural"):
        return job
    for attempt in range(2):
        out, _ = llm.call(MODEL, SYSTEM, PROMPT.format(address=job["address_text"], window=job["window_text"], text=job["text"],
                                              urgency=URGENCY[job["priority"]]),
                          max_tokens=250, tag="rewrite")
        out = out.strip().strip('"')
        if job["address_text"] in out and job["window_text"].lower() in out.lower():
            return {**job, "text_natural": out, "rewrite_ok": True}
    return {**job, "text_natural": job["text"], "rewrite_ok": False}


if __name__ == "__main__":
    llm.load_env()
    f = DATA / "days.json"
    days = json.loads(f.read_text())
    with ThreadPoolExecutor(4) as ex:
        for d in days:
            d["jobs"] = list(ex.map(rewrite, d["jobs"]))
            f.write_text(json.dumps(days, indent=1))
    jobs = [j for d in days for j in d["jobs"]]
    print(len(jobs), "jobs;", sum(not j["rewrite_ok"] for j in jobs), "kept template (address or times not copied)")
