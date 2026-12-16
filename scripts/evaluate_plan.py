"""Score the planners, always replaying the plan on REAL drive times with the TRUE job facts.

    python scripts/evaluate_plan.py --split dev

A. planners on the true jobs:   greedy (by hand) | OR-Tools first plan | OR-Tools + 5 s improvement
B. no map:                      OR-Tools planned on straight-line guesses (40 and 30 km/h)
C. end to end:                  OR-Tools planned on the jobs each reader understood from the customer
                                wording (rules / gpt / claude); a wrong skill sends the wrong tech, a
                                wrong window makes the tech late, a wrong priority drops the wrong job
Writes results/plan_<split>.json
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dispatch import data_gen, geo, plan

KEYS = ["jobs", "served", "emergency_total", "emergency_served", "high_total", "high_served", "normal_served",
        "late", "late_minutes", "wrong_skill", "wrong_address", "overtime_min", "drive_min"]


def add(tot, m):
    for k in KEYS:
        tot[k] = round(tot.get(k, 0) + m[k], 1)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--split", default="dev")
    p.add_argument("--seconds", type=int, default=5)
    a = p.parse_args()
    mat = geo.matrix()
    sl = {s: geo.straight_line_minutes(s) for s in (40, 30)}
    days = data_gen.load(a.split)
    read = {}
    for m in ("rules", "gpt", "claude"):
        f = ROOT / "results" / f"jobs_{m}_natural_{a.split}.json"
        if f.exists():
            for j in json.loads(f.read_text()):
                read.setdefault(m, {}).setdefault(j["day"], []).append(j)
    res = {}
    for d in days:
        truth = d["jobs"]
        runs = {"A greedy": lambda: plan.greedy(truth, mat),
                "A ortools_first": lambda: plan.optimise(truth, mat, local_search=False),
                "A ortools_5s": lambda: plan.optimise(truth, mat, seconds=a.seconds),
                "B straight_40kmh": lambda: plan.optimise(truth, sl[40], seconds=a.seconds),
                "B straight_30kmh": lambda: plan.optimise(truth, sl[30], seconds=a.seconds)}
        for m, by_day in read.items():
            runs[f"C read_{m}"] = (lambda js: lambda: plan.optimise(js, mat, seconds=a.seconds))(by_day[d["day"]])
        for name, fn in runs.items():
            pl = fn()
            believed = read[name[7:]][d["day"]] if name.startswith("C read_") else None
            add(res.setdefault(name, {}), plan.simulate(pl, truth, mat, believed=believed))
        print("day", d["day"], {k: v["served"] for k, v in res.items()})
    for r in res.values():
        r["served_pct"] = round(r["served"] / r["jobs"], 3)
        r["drive_min_per_job"] = round(r["drive_min"] / max(1, r["served"]), 1)
    (ROOT / "results" / f"plan_{a.split}.json").write_text(json.dumps(res, indent=1))
    for k, r in res.items():
        print(f"{k:20} served {r['served']}/{r['jobs']} ({r['served_pct']:.1%}) emerg {r['emergency_served']}/"
              f"{r['emergency_total']} high {r['high_served']}/{r['high_total']} late {r['late']} "
              f"wrong_skill {r['wrong_skill']} overtime {r['overtime_min']} drive/job {r['drive_min_per_job']}")


if __name__ == "__main__":
    main()
