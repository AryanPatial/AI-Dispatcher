"""Turn a free-text job request into a structured job.

Three readers, same output {"job_type", "priority", "window_start", "window_end", "address"}:
  rules   keyword and regex rules (free). NOTE: written by the same person who wrote the request
          generator, so they are an optimistic baseline: they know the phrasings.
  gpt     GPT-4o-mini (OpenAI API), JSON mode
  claude  Claude Haiku 4.5 (AWS Bedrock)
Then locate(): the address text goes to Amazon Location geocoding, and the result is matched to
the nearest known customer location (within 200 m). No match -> the job needs a person.
"""
import json
import re

from . import llm
from .company import JOB_TYPES, PRIORITIES, PRIORITY_HELP, SHIFT, hhmm, minutes
from .geo import DATA, REGION, haversine_km, locations

MODELS = {"gpt": "gpt-4o-mini", "claude": "us.anthropic.claude-haiku-4-5-20251001-v1:0"}

SYSTEM = "You turn customer job requests for a home-repair company into structured data. Reply with JSON only."
TYPES = "\n".join(f"- {k}: {v[2]}" for k, v in JOB_TYPES.items())
PROMPT = """Job types:
{types}

Priority: {prio}

Time window = when the technician may ARRIVE. Work day is 08:00-17:00 (24-hour clock).
"morning" = 08:00-12:00, "afternoon"/"after lunch" = 12:00-17:00, "any time"/"all day"/"as soon as
possible" = 08:00-17:00. "after X" = X to 17:00, "before X" = 08:00 to X. Hours like "between 3 and 5"
inside the work day are 15:00-17:00.

Request:
<<<
{text}
>>>

Return JSON: {{"job_type": one of {types_list}, "priority": one of {prios}, "window_start": "HH:MM",
"window_end": "HH:MM", "address": "street address exactly as written, with city if given"}}"""


def prompt(text):
    return PROMPT.format(types=TYPES, prio=PRIORITY_HELP, text=text, types_list=list(JOB_TYPES), prios=PRIORITIES)


def clean(r):
    """Make any model output safe to plan with: unknown values fall back to safe defaults."""
    jt = r.get("job_type") if r.get("job_type") in JOB_TYPES else None
    pr = str(r.get("priority", "")).lower()
    pr = pr if pr in PRIORITIES else "normal"
    try:
        ws, we = minutes(str(r["window_start"])), minutes(str(r["window_end"]))
        ws, we = max(ws, SHIFT[0]), min(we, SHIFT[1])
        if ws >= we:
            raise ValueError
    except (KeyError, ValueError):
        ws, we = SHIFT
    return {"job_type": jt, "priority": pr, "window_start": hhmm(ws), "window_end": hhmm(we),
            "address": str(r.get("address") or "").strip()}


def read_llm(text, which, ledger=None):
    out, usd = llm.call(MODELS[which], SYSTEM, prompt(text), max_tokens=150, ledger=ledger, tag=f"read-{which}")
    return clean(llm.parse_json(out)), usd


# ---------- rules ----------
TYPE_RULES = [  # first match wins; order matters
    ("appliance_repair", r"fridge|refrigerator|freezer|washer|dryer|dishwasher|oven|microwave"),
    ("water_heater", r"water heater|hot water"),
    ("thermostat_install", r"thermostat"),
    ("hvac_maintenance", r"tune-up|tune up|maintenance|inspection|checked before"),
    ("heating_repair", r"furnace|heat pump|no heat|heater|heating"),
    ("ac_repair", r"\bac\b|air condition|central air|cooling"),
    ("toilet_repair", r"toilet"),
    ("drain_clog", r"drain|clog|backed up"),
    ("pipe_leak", r"pipe|leak|burst"),
    ("breaker_issue", r"breaker|panel|lost power"),
    ("light_install", r"fan|light fixture|pendant|porch light|fixture"),
    ("outlet_repair", r"outlet|switch"),
]
EMERGENCY = r"pouring|spraying|spark|smok|burning|flooding|freezing|newborn|\b90\b|heart condition|55 degrees"
HIGH = r"\btoday\b|urgent|as soon as|asap"


SUFFIX = (r"(?:Dr|Drive|Rd|Road|Ln|Lane|Ave|Avenue|St|Street|Blvd|Boulevard|Fwy|Freeway|Pkwy|Parkway|Expy|"
          r"Expressway|Pl|Place|Ct|Court|Cir|Circle|Way|Trl|Trail)")
# house number, street words, a street suffix, then optional ", City[, TX ZIP]"
ADDRESS = (r"\b\d{1,6} (?:[NSEW] )?(?:[A-Z][A-Za-z']*\s){1,4}" + SUFFIX + r"\b(?: [NSEW]\b)?"
           r"(?:,? [A-Z][a-z]+(?: [A-Z][a-z]+)?(?:, TX)?(?: \d{5}(?:-\d{4})?)?)?")


def _hour(h, default_pm=True):
    h = int(h)
    return h + 12 if default_pm and h < 8 else h


def read_rules(text):
    t = text.lower()
    jt = next((k for k, rx in TYPE_RULES if re.search(rx, t)), "hvac_maintenance")
    pr = "emergency" if re.search(EMERGENCY, t) else "high" if re.search(HIGH, t) and "fine but today" not in t else "normal"
    ws, we = SHIFT
    if m := re.search(r"(\d{1,2}):(\d{2}) to (\d{1,2}):(\d{2})", t):
        ws, we = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    elif m := re.search(r"(?:between|from) (\d{1,2}) (?:and|to) (\d{1,2})|(\d{1,2})-(\d{1,2}) window", t):
        a, b = (m[1], m[2]) if m[1] else (m[3], m[4])
        ws, we = _hour(a) * 60, _hour(b) * 60
    elif m := re.search(r"(?:after|not before) (\d{1,2}):(\d{2})", t):
        ws = int(m[1]) * 60 + int(m[2])
    elif re.search(r"morning|before noon|leave at 12", t):
        we = 720
    elif re.search(r"afternoon|after lunch|after 12", t):
        ws = 720
    m = re.search(ADDRESS, text)
    addr = m[0] if m else ""
    return clean({"job_type": jt, "priority": pr, "window_start": hhmm(ws), "window_end": hhmm(we), "address": addr})


# ---------- address -> known location ----------
_cache = None


def geocode(address):
    """Amazon Location geocode -> [lon, lat] or None. Cached by exact text in geocode_cache.json."""
    global _cache
    f = DATA / "geocode_cache.json"
    if _cache is None:
        _cache = json.loads(f.read_text()) if f.exists() else {}
    if address not in _cache:
        import boto3
        places = boto3.client("geo-places", region_name=REGION)
        items = places.geocode(QueryText=address, BiasPosition=[-96.80, 32.85], MaxResults=1).get("ResultItems", [])
        _cache[address] = items[0]["Position"] if items else None
        f.write_text(json.dumps(_cache, indent=0))
    return _cache[address]


def locate(address, max_km=0.2):
    """Amazon Location geocode (cached by text), then the nearest known customer location."""
    if not address:
        return None
    pos = geocode(address)
    if pos is None:
        return None
    here = {"lon": pos[0], "lat": pos[1]}
    best = min((l for l in locations() if l["loc_id"] != "DEPOT"), key=lambda l: haversine_km(l, here))
    return best["loc_id"] if haversine_km(best, here) <= max_km else None
