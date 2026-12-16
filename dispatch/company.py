"""The made-up field-service company: technicians, job types, shift, priorities.

Kept free of imports so AWS Lambda and the prompts can use it as is.
"""
SHIFT = (8 * 60, 17 * 60)  # 08:00-17:00, in minutes after midnight

TECHS = [
    {"tech_id": "T1", "name": "Maria", "skills": ["hvac", "electrical"]},
    {"tech_id": "T2", "name": "Carlos", "skills": ["hvac"]},
    {"tech_id": "T3", "name": "Priya", "skills": ["plumbing"]},
    {"tech_id": "T4", "name": "James", "skills": ["plumbing", "appliance"]},
    {"tech_id": "T5", "name": "Wei", "skills": ["electrical", "appliance"]},
    {"tech_id": "T6", "name": "Aisha", "skills": ["hvac", "plumbing"]},
]

# job type -> (skill needed, standard minutes on site, what it means)
JOB_TYPES = {
    "ac_repair": ("hvac", 90, "air conditioning not cooling, not turning on, or leaking from the indoor unit"),
    "heating_repair": ("hvac", 90, "furnace or heat pump not heating"),
    "thermostat_install": ("hvac", 45, "install or replace a thermostat"),
    "hvac_maintenance": ("hvac", 60, "routine AC or furnace tune-up, filter change, inspection"),
    "pipe_leak": ("plumbing", 60, "leaking or burst water pipe, leak under a sink"),
    "drain_clog": ("plumbing", 45, "clogged sink, shower, tub or main drain (not an appliance)"),
    "water_heater": ("plumbing", 120, "no hot water, water heater leaking or replacement"),
    "toilet_repair": ("plumbing", 45, "toilet running, clogged, leaking or broken"),
    "outlet_repair": ("electrical", 45, "dead, loose or sparking wall outlet or switch"),
    "breaker_issue": ("electrical", 60, "breaker keeps tripping, panel problems, partial power loss"),
    "light_install": ("electrical", 60, "install a light fixture, ceiling fan or new switch"),
    "appliance_repair": ("appliance", 75, "fridge, freezer, washer, dryer, dishwasher, oven or microwave repair"),
}

PRIORITIES = ["emergency", "high", "normal"]
EMERGENCY_BY = 11 * 60  # company rule: a tech must reach every emergency by 11:00
# a dropped job costs this much in the optimiser (minutes-equivalent): emergencies are never dropped
DROP_PENALTY = {"emergency": 1_000_000, "high": 2_000, "normal": 400}
PRIORITY_HELP = ("emergency = danger or damage happening now (water pouring, sparks, burning smell, no heat for a "
                 "vulnerable person); high = the customer explicitly says it is urgent or must be done today, but "
                 "there is no danger; normal = everything else. Every request is for a visit today, so that alone "
                 "does not make it high; if no urgency is stated, it is normal")


def hhmm(m):
    return f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def minutes(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)
