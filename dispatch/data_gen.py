"""Generate 30 days of job requests, written the way customers and call-centre staff write them.

    python -m dispatch.data_gen      -> data/days.json

Every request has a known right answer (job type, priority, time window, address), so the
readers can be scored. Days 1-10 are dev (for building), days 11-30 are test (run once).
Some phrasings are traps for keyword rules: "fridge not cooling" is an appliance job, not AC;
"washer won't drain" is an appliance, not a clogged drain; "AC leaking water" is AC, not a pipe;
"no hot water" is the water heater.
"""
import json
import random

from .company import hhmm
from .geo import DATA, locations

SEED = 7
N_DAYS, DEV_DAYS = 30, 10

PROBLEMS = {
    "ac_repair": ["my AC is blowing warm air", "the air conditioner won't turn on", "AC unit is running but the house "
                  "won't get below 85", "the AC indoor unit is leaking water onto the floor", "the outside AC unit is "
                  "making a loud grinding noise and the house is warm", "central air stopped cooling last night"],
    "heating_repair": ["the furnace is not producing heat", "heat pump runs but only blows cold air", "no heat in the "
                       "house since yesterday", "furnace keeps shutting off after a minute", "the heater makes a "
                       "clicking sound and never lights"],
    "thermostat_install": ["I bought a smart thermostat and need it installed", "please replace our old thermostat, "
                           "the screen is blank", "need a new thermostat put in, the old one is stuck on 78",
                           "want a programmable thermostat installed"],
    "hvac_maintenance": ["need my yearly AC tune-up", "please schedule a furnace inspection before winter", "routine "
                         "HVAC maintenance and filter change", "want the AC checked before summer, nothing is broken"],
    "pipe_leak": ["there's a leak under the kitchen sink", "a pipe in the garage is dripping", "water is leaking from a "
                  "pipe in the wall, we can see a wet spot", "the pipe under the bathroom vanity is leaking",
                  "a pipe burst in the laundry room"],
    "drain_clog": ["the kitchen sink won't drain", "shower drain is clogged, water stands for an hour", "bathtub drains "
                   "really slowly", "the bathroom sink is backed up"],
    "water_heater": ["we have no hot water", "the water heater is leaking from the bottom", "hot water runs out after "
                     "two minutes", "need the water heater replaced, it's 15 years old"],
    "toilet_repair": ["the toilet keeps running", "toilet is clogged and a plunger didn't help", "the toilet rocks and "
                      "leaks at the base", "toilet won't flush, the handle is loose"],
    "outlet_repair": ["two outlets in the living room stopped working", "an outlet in the kitchen is loose and warm",
                      "the light switch in the hallway does nothing", "outlet sparked when I plugged in the vacuum"],
    "breaker_issue": ["the breaker keeps tripping when I use the microwave", "half the house lost power but the "
                      "neighbors are fine", "a breaker trips every evening", "the electrical panel buzzes"],
    "light_install": ["need a ceiling fan installed in the bedroom", "want a new light fixture put in over the dining "
                      "table", "please install two new pendant lights", "replace the porch light fixture"],
    "appliance_repair": ["the fridge is not cooling", "freezer stopped freezing, food is thawing", "the washer won't "
                         "drain", "dryer runs but doesn't heat", "dishwasher leaves dishes dirty and water in the "
                         "bottom", "the oven won't heat up", "microwave turns on but doesn't heat"],
}

URGENT = {
    "emergency": {"pipe_leak": ["water is pouring through the ceiling", "water is spraying everywhere and I can't find "
                                "the shutoff"],
                  "outlet_repair": ["it sparked and there's a burning smell", "the outlet is smoking"],
                  "breaker_issue": ["there's a burning smell from the panel", "the panel is hot to the touch and smells "
                                    "like burning plastic"],
                  "heating_repair": ["my mother is 90 and lives here, the house is freezing", "we have a newborn and "
                                     "the house is at 55 degrees"],
                  "water_heater": ["the water heater is flooding the garage"],
                  "ac_repair": ["my father has a heart condition and it's 98 inside"]},
    "high": ["please come today if at all possible", "we really need this fixed today", "urgent please, guests arriving "
             "tonight", "it's pretty urgent", "as soon as you can today please"],
    "normal": ["no rush", "whenever you have an opening", "not urgent", "", "", "", "any day this week is fine but "
               "today works"],
}

# window kind -> (start, end) in minutes, and ways people say it
WINDOWS = [
    ("anytime", 480, 1020, ["any time today works", "I'm home all day", "whenever today", "we're home all day"]),
    ("morning", 480, 720, ["mornings only please", "before noon please", "I can only do the morning",
                           "need someone in the morning, I leave at 12"]),
    ("afternoon", 720, 1020, ["afternoon is best", "after lunch please", "after 12 works", "I'm only home in the "
                              "afternoon"]),
]
for s in (540, 600, 660, 780, 840, 900):
    a, b = hhmm(s), hhmm(s + 120)
    h1, h2 = (s // 60 - 1) % 12 + 1, ((s + 120) // 60 - 1) % 12 + 1
    WINDOWS.append((f"{a}-{b}", s, s + 120, [f"between {h1} and {h2}", f"from {h1} to {h2} only",
                                             f"I can be there {a} to {b}", f"{h1}-{h2} window please"]))
for s in (600, 780, 870):
    WINDOWS.append((f"after {hhmm(s)}", s, 1020, [f"any time after {hhmm(s)}", f"not before {hhmm(s)}"]))

FIRST = ["Maria", "John", "Linda", "Ahmed", "Grace", "Tom", "Rosa", "Kevin", "Mei", "Dwayne", "Sara", "Luis",
         "Fatima", "Brian", "Nancy", "Omar", "Julie", "Ravi", "Tanya", "Greg"]
LAST = ["Lopez", "Smith", "Nguyen", "Johnson", "Patel", "Garcia", "Brown", "Kim", "Williams", "Davis", "Hernandez",
        "Martin", "Okafor", "Clark", "Reyes", "Turner"]


def street_variant(addr, rng):
    """People don't type addresses the same way: drop the ZIP+4, the city, or spell out 'Dr'."""
    street = addr.split(",")[0]
    rest = addr[len(street):]
    city = addr.split(",")[1].strip()
    if rng.random() < 0.3:  # spell out the suffix, only when it is the last word
        long = {"Dr": "Drive", "Ave": "Avenue", "St": "Street", "Ln": "Lane", "Rd": "Road", "Blvd": "Boulevard"}
        words = street.split()
        if words[-1] in long:
            street = " ".join(words[:-1] + [long[words[-1]]])
    choice = rng.random()
    if choice < 0.4:
        return street + rest.split("-")[0] if "-" in rest else street + rest  # drop the ZIP+4 ending
    if choice < 0.7:
        return f"{street}, {city}"
    return street + rest


def write(rng, job, addr, window_phrase, urgency_phrase, problem):
    name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    style = rng.randrange(3)
    if style == 0:  # customer email
        parts = [f"Hi, {problem}.", urgency_phrase.capitalize() + "." if urgency_phrase else "",
                 f"Address is {addr}.", window_phrase.capitalize() + ".", f"Thanks, {name}"]
    elif style == 1:  # call-centre note
        parts = [f"Caller {name} at {addr}.", f"Says {problem}.", urgency_phrase.capitalize() + "." if urgency_phrase
                 else "", f"Availability: {window_phrase}.", f"Callback {rng.randint(200, 999)}-555-{rng.randint(1000, 9999)}."]
    else:  # web form free text
        parts = [f"{problem.capitalize()}!" if job["priority"] == "emergency" else f"{problem.capitalize()}.",
                 f"{window_phrase}.", urgency_phrase + "." if urgency_phrase else "", f"{addr} ({name})"]
    return " ".join(p for p in parts if p)


def make_job(rng, loc, day, k):
    jtype = rng.choice(list(PROBLEMS))
    roll = rng.random()
    can_emergency = jtype in URGENT["emergency"]
    priority = "emergency" if can_emergency and roll < 0.25 else "high" if roll < 0.45 else "normal"
    if priority == "emergency":
        kind, ws, we, phrases = WINDOWS[0]
        window_phrase = rng.choice(["please send someone right away", "as soon as possible", "anyone available now"])
        urgency = rng.choice(URGENT["emergency"][jtype])
    else:
        kind, ws, we, phrases = rng.choice(WINDOWS)
        window_phrase = rng.choice(phrases)
        urgency = rng.choice(URGENT[priority])
    job = {"job_id": f"D{day:02d}-J{k:02d}", "day": day, "loc_id": loc["loc_id"], "address": loc["address"],
           "job_type": jtype, "priority": priority, "window_start": hhmm(ws), "window_end": hhmm(we),
           "window_kind": kind}
    job["window_text"] = window_phrase
    job["address_text"] = street_variant(loc["address"], rng)
    job["text"] = write(rng, job, job["address_text"], window_phrase, urgency, rng.choice(PROBLEMS[jtype]))
    return job


def build():
    rng = random.Random(SEED)
    locs = [l for l in locations() if l["loc_id"] != "DEPOT"]
    days = []
    for day in range(1, N_DAYS + 1):
        picks = rng.sample(locs, rng.randint(34, 40))
        jobs = [make_job(rng, loc, day, k) for k, loc in enumerate(picks)]
        days.append({"day": day, "split": "dev" if day <= DEV_DAYS else "test", "jobs": jobs})
    (DATA / "days.json").write_text(json.dumps(days, indent=1))
    return days


def load(split=None):
    days = json.loads((DATA / "days.json").read_text())
    return [d for d in days if split in (None, d["split"])]


if __name__ == "__main__":
    days = build()
    jobs = [j for d in days for j in d["jobs"]]
    from collections import Counter
    print(len(days), "days,", len(jobs), "jobs; dev", sum(len(d["jobs"]) for d in days if d["split"] == "dev"),
          "test", sum(len(d["jobs"]) for d in days if d["split"] == "test"))
    print(Counter(j["priority"] for j in jobs))
    for j in jobs[:4]:
        print("-", j["text"], "\n   ", {k: j[k] for k in ("job_type", "priority", "window_start", "window_end")})
