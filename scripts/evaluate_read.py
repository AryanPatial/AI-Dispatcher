"""Score the request readers.

    python scripts/evaluate_read.py --method gpt --text natural --split dev

--method  rules | gpt | claude
--text    template (the generator's wording) | natural (rewritten by Nova Pro; only the jobs whose
          rewrite passed the address/times check are scored, the rest are reported separately)
Writes results/read_<method>_<text>_<split>.json (scores) and
       results/jobs_<method>_<text>_<split>.json (what was read, for planning later).
Answers are cached per job in results/cache/read/<method>_<text>/ so nothing is paid for twice.
"""
import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dispatch import data_gen, llm, read
from dispatch.company import JOB_TYPES

FIELDS = ["job_type", "skill", "priority", "window", "location"]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--method", required=True)
    p.add_argument("--text", default="template")
    p.add_argument("--split", default="dev")
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    llm.load_env()
    jobs = [j for d in data_gen.load(a.split) for j in d["jobs"]]
    cache = ROOT / "results" / "cache" / "read" / f"{a.method}_{a.text}"
    cache.mkdir(parents=True, exist_ok=True)

    def one(j):
        f = cache / f"{j['job_id']}.json"
        if f.exists():
            return json.loads(f.read_text())
        text = j["text"] if a.text == "template" else j["text_natural"]
        if a.method == "rules":
            r, usd = read.read_rules(text), 0.0
        else:
            r, usd = read.read_llm(text, a.method)
        r = {**r, "cost_usd": usd}
        f.write_text(json.dumps(r))
        return r

    with ThreadPoolExecutor(a.workers) as ex:
        outs = list(ex.map(one, jobs))
    read_jobs, rows = [], []
    for j, r in zip(jobs, outs):
        loc = read.locate(r["address"])  # Amazon Location geocode, cached
        rj = {"job_id": j["job_id"], "day": j["day"], "loc_id": loc, **{k: r[k] for k in
              ("job_type", "priority", "window_start", "window_end", "address")}}
        if rj["job_type"] is None:  # unreadable type: plan it as the most common skill's check-up
            rj["job_type"] = "hvac_maintenance"
        read_jobs.append(rj)
        rows.append({"scored": a.text == "template" or j.get("rewrite_ok", False),
                     "job_type": r["job_type"] == j["job_type"],
                     "skill": r["job_type"] is not None and JOB_TYPES[r["job_type"]][0] == JOB_TYPES[j["job_type"]][0],
                     "priority": r["priority"] == j["priority"],
                     "window": (r["window_start"], r["window_end"]) == (j["window_start"], j["window_end"]),
                     "location": loc == j["loc_id"], "true_priority": j["priority"], "read_priority": r["priority"],
                     "cost": r["cost_usd"]})
    s = [x for x in rows if x["scored"]]
    n = len(s)
    emerg = [x for x in s if x["true_priority"] == "emergency"]
    rep = {"method": a.method, "text": a.text, "split": a.split, "jobs_scored": n,
           "jobs_not_rewritten": len(rows) - n,
           **{f: round(sum(x[f] for x in s) / n, 3) for f in FIELDS},
           "all_fields": round(sum(all(x[f] for f in FIELDS) for x in s) / n, 3),
           "emergency_recall": round(sum(x["read_priority"] == "emergency" for x in emerg) / max(1, len(emerg)), 3),
           "false_emergencies": sum(x["read_priority"] == "emergency" and x["true_priority"] != "emergency" for x in s),
           "cost_usd": round(sum(x["cost"] for x in rows), 4)}
    out = ROOT / "results"
    (out / f"read_{a.method}_{a.text}_{a.split}.json").write_text(json.dumps(rep, indent=1))
    (out / f"jobs_{a.method}_{a.text}_{a.split}.json").write_text(json.dumps(read_jobs))
    print(json.dumps(rep))


if __name__ == "__main__":
    main()
