"""Score the dispatcher agent on the morning-change scenarios.

    python scripts/evaluate_agent.py --which claude --split dev

A scenario is correct only if the final day (who is off; every job's place, type, priority,
window) exactly matches the expected one, i.e. every asked change made and nothing else touched.
Also checks that replan was called. Results cached per scenario in results/cache/agent/<which>/.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dispatch import agent, data_gen, geo, llm, scenarios


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--which", default="claude")
    p.add_argument("--split", default="dev")
    a = p.parse_args()
    llm.load_env()
    mat = geo.matrix()
    days = {d["day"]: d for d in data_gen.load()}
    scs = [s for s in scenarios.build(list(days.values())) if s["split"] == a.split]
    cache = ROOT / "results" / "cache" / "agent" / a.which
    cache.mkdir(parents=True, exist_ok=True)
    rows = []
    for s in scs:
        f = cache / f"day{s['day']:02d}.json"
        if f.exists():
            rows.append(json.loads(f.read_text()))
            continue
        jobs = days[s["day"]]["jobs"]
        state = agent.Day(jobs, mat)
        out = agent.run(state, s["message"], a.which)
        right = agent.Day.__new__(agent.Day)
        right.jobs = {j["job_id"]: dict(j) for j in jobs}
        right.off = set()
        scenarios.apply(right, s["expected"])
        sc = scenarios.score(state, right)
        row = {"day": s["day"], "message": s["message"], "expected": s["expected"], **sc,
               "changes": state.changes, "calls": [(c[0], c[1]) for c in out["calls"]], "tool_errors":
               sum("error" in c[2] for c in out["calls"]), "note": out["note"], "cost_usd": out["cost_usd"],
               "dropped_after": state.plan["dropped"]}
        f.write_text(json.dumps(row, indent=1))
        rows.append(row)
        print(s["day"], "OK " if sc["correct"] else "BAD", sc["differences"], "|", s["message"][:90])
    n = len(rows)
    rep = {"which": a.which, "split": a.split, "scenarios": n,
           "correct": sum(r["correct"] for r in rows), "correct_rate": round(sum(r["correct"] for r in rows) / n, 3),
           "replanned": sum(r["replanned"] for r in rows), "tool_errors": sum(r["tool_errors"] for r in rows),
           "avg_tool_calls": round(sum(len(r["calls"]) for r in rows) / n, 1),
           "cost_usd": round(sum(r["cost_usd"] for r in rows), 4)}
    (ROOT / "results" / f"agent_{a.which}_{a.split}.json").write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep))


if __name__ == "__main__":
    main()
