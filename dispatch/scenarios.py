"""Morning-change messages with a known right answer, one per day (days 1-10 dev, 11-30 test).

Each scenario: a message like "Wei is out sick. The Lupton Dr customer cancelled." and the exact
changes that should be made. score() compares the agent's final day state with the expected one.
"""
import random

from .company import JOB_TYPES, TECHS
from .geo import locations

TECH_NAME = {t["tech_id"]: t["name"] for t in TECHS}


def street(addr):
    """'7023 Lupton Dr, Dallas, TX ...' -> 'Lupton Dr'"""
    return " ".join(addr.split(",")[0].split()[1:])


def make(day, rng):
    jobs = day["jobs"]
    by_street = {}
    for j in jobs:
        by_street.setdefault(street(j["address"]), []).append(j)
    unique = [js[0] for js in by_street.values() if len(js) == 1]  # jobs you can name by street alone
    rng.shuffle(unique)
    used_today = {j["loc_id"] for j in jobs}
    free_locs = [l for l in locations() if l["loc_id"] not in used_today and l["loc_id"] != "DEPOT"]
    if rng.random() < 0.15:
        j = unique.pop()
        return {"message": rng.choice([f"FYI the customer on {street(j['address'])} called to confirm their visit. "
                                       "Nothing else today.", f"Quick note: {street(j['address'])} job is still on, "
                                       "they just wanted to check the time. No changes."]), "expected": []}
    kinds = rng.sample(["tech_off", "cancel", "priority", "window", "add"], rng.choice([1, 2, 2, 3]))
    parts, expected = [], []
    for k in kinds:
        if k == "tech_off":
            t = rng.choice(TECHS)
            parts.append(rng.choice([f"{t['name']} called in sick.", f"{t['name']} is off today, family emergency.",
                                     f"{t['name']}'s van is in the shop, so {t['name']} can't work today."]))
            expected.append(("tech_off", t["tech_id"]))
        elif k == "cancel":
            j = unique.pop()
            parts.append(rng.choice([f"The customer on {street(j['address'])} cancelled.", f"Cancel the "
                                     f"{street(j['address'])} job, they fixed it themselves."]))
            expected.append(("cancel", j["job_id"]))
        elif k == "priority":
            j = next((x for x in unique if x["priority"] != "emergency"), None)
            if j is None:
                continue
            unique.remove(j)
            if j["priority"] == "high" and rng.random() < 0.4:
                parts.append(f"The {street(j['address'])} customer says it's not urgent anymore, any day is fine.")
                expected.append(("priority", j["job_id"], "normal"))
            else:
                skill = JOB_TYPES[j["job_type"]][0]
                why = {"plumbing": "water everywhere now", "electrical": "there's a burning smell now"}.get(
                    skill, "the customer says it's getting dangerous")
                parts.append(rng.choice([f"{street(j['address'])} just called back, {why}. Make it an emergency.",
                                         f"Treat the {street(j['address'])} job as an emergency, {why}."]))
                expected.append(("priority", j["job_id"], "emergency"))
        elif k == "window":
            j = unique.pop()
            s, e, said = rng.choice([("14:30", "17:00", "can only do after 2:30 pm now"),
                                     ("09:00", "11:00", "now needs us between 9 and 11 am"),
                                     ("08:00", "12:00", "can only do the morning now"),
                                     ("12:00", "17:00", "moved to the afternoon, any time after noon")])
            parts.append(f"The customer on {street(j['address'])} {said}.")
            expected.append(("window", j["job_id"], s, e))
        elif k == "add":
            loc = rng.choice(free_locs)
            jt, pr, s, e, said = rng.choice([
                ("pipe_leak", "emergency", "08:00", "17:00", "New emergency: burst pipe at {a}, send someone ASAP."),
                ("thermostat_install", "normal", "12:00", "17:00", "Add a thermostat install at {a}, afternoon, "
                                                                   "not urgent."),
                ("appliance_repair", "high", "08:00", "17:00", "Squeeze in a fridge repair at {a} today please, "
                                                               "they're home all day."),
                ("outlet_repair", "emergency", "08:00", "17:00", "Emergency at {a}: outlet is smoking. Send someone "
                                                                 "now.")])
            parts.append(said.format(a=loc["address"]))
            expected.append(("add", loc["loc_id"], jt, pr, s, e))
    return {"message": " ".join(parts), "expected": expected}


def build(days, seed=3):
    rng = random.Random(seed)
    return [{"day": d["day"], "split": d["split"], **make(d, rng)} for d in days]


def apply(day_state, expected):
    """Make the expected changes directly (no AI) -> the right answer's state."""
    for ch in expected:
        if ch[0] == "tech_off":
            day_state.off.add(ch[1])
        elif ch[0] == "cancel":
            del day_state.jobs[ch[1]]
        elif ch[0] == "priority":
            day_state.jobs[ch[1]]["priority"] = ch[2]
        elif ch[0] == "window":
            day_state.jobs[ch[1]]["window_start"], day_state.jobs[ch[1]]["window_end"] = ch[2], ch[3]
        elif ch[0] == "add":
            day_state.jobs[f"ADD-{ch[1]}"] = {"loc_id": ch[1], "job_type": ch[2], "priority": ch[3],
                                              "window_start": ch[4], "window_end": ch[5]}
    return day_state


def fingerprint(state):
    """What must match: who is off, and each job's place/type/priority/window (new jobs by location)."""
    jobs = sorted((j["loc_id"], j["job_type"], j["priority"], j["window_start"], j["window_end"])
                  for j in state.jobs.values())
    return {"off": sorted(state.off), "jobs": jobs}


def score(agent_state, right_state):
    a, b = fingerprint(agent_state), fingerprint(right_state)
    wrong = len(set(a["jobs"]) ^ set(b["jobs"])) + len(set(a["off"]) ^ set(b["off"]))
    return {"correct": a == b, "differences": wrong, "replanned": agent_state.replanned}
