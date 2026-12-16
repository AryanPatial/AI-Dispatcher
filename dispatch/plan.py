"""Build a day's routes, and check any plan against real drive times.

optimise()  OR-Tools vehicle routing with time windows:
            - every tech starts and ends at the depot, works 08:00-17:00 (hard limit)
            - a tech must ARRIVE inside the customer's window (emergencies: by 11:00 if the customer is
              available then)
            - a job can only go to a tech with the right skill
            - a job may be left for tomorrow ("dropped") at a cost; emergencies cost so much
              that they are dropped only if impossible
            - goal: least total driving + drop costs
greedy()    the "by hand" baseline: emergencies first, then by window start; each job goes to
            the qualified tech who can get there earliest (added to the end of their route).
simulate()  replays a plan with the TRUE job facts and a drive-time matrix, and counts what
            really happens: late arrivals, wrong skill, wrong address, overtime, driving.
"""
import math

from .company import DROP_PENALTY, EMERGENCY_BY, JOB_TYPES, SHIFT, TECHS, minutes

TECH = {t["tech_id"]: t for t in TECHS}


def _prep(jobs, mat):
    idx = {lid: i for i, lid in enumerate(mat["ids"])}
    out = []
    for j in jobs:
        skill, dur, _ = JOB_TYPES[j["job_type"]]
        we = minutes(j["window_end"])
        if j["priority"] == "emergency" and minutes(j["window_start"]) < EMERGENCY_BY:
            we = min(we, EMERGENCY_BY)  # rule applies only if the customer is reachable before 11:00
        out.append({**j, "skill": skill, "duration": dur, "node": idx[j["loc_id"]],
                    "ws": minutes(j["window_start"]), "we": we})
    return out


def _travel(mat, a, b):
    return int(math.ceil(mat["minutes"][a][b]))


def optimise(jobs, mat, techs=None, seconds=10, local_search=True):
    """jobs: dicts with job_id, loc_id, job_type, priority, window_start, window_end.
    Jobs with loc_id None (address not found) are left out and reported as unplaced."""
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    techs = [t["tech_id"] for t in TECHS] if techs is None else techs
    unplaced = [j["job_id"] for j in jobs if not j.get("loc_id")]
    js = _prep([j for j in jobs if j.get("loc_id")], mat)
    if not techs or not js:  # nobody working, or nothing to do
        return {"routes": {t: [] for t in techs}, "dropped": [j["job_id"] for j in js], "unplaced": unplaced}
    depot = mat["ids"].index("DEPOT")
    nodes = [depot] + [j["node"] for j in js]  # routing node i -> matrix index
    service = [0] + [j["duration"] for j in js]
    mgr = pywrapcp.RoutingIndexManager(len(nodes), len(techs), 0)
    rt = pywrapcp.RoutingModel(mgr)

    drive = [[_travel(mat, a, b) for b in nodes] for a in nodes]  # whole tables, so the solver
    work = [[service[i] + drive[i][k] for k in range(len(nodes))] for i in range(len(nodes))]  # never calls Python
    drive_idx = rt.RegisterTransitMatrix(drive)
    time_idx = rt.RegisterTransitMatrix(work)
    rt.SetArcCostEvaluatorOfAllVehicles(drive_idx)
    rt.AddDimension(time_idx, SHIFT[1] - SHIFT[0], SHIFT[1], False, "Time")  # waiting allowed; day ends 17:00
    tdim = rt.GetDimensionOrDie("Time")
    for v in range(len(techs)):
        tdim.CumulVar(rt.Start(v)).SetRange(SHIFT[0], SHIFT[1])
        tdim.CumulVar(rt.End(v)).SetRange(SHIFT[0], SHIFT[1])
        rt.AddVariableMinimizedByFinalizer(tdim.CumulVar(rt.End(v)))
    for n, j in enumerate(js, start=1):
        i = mgr.NodeToIndex(n)
        tdim.CumulVar(i).SetRange(j["ws"], j["we"])  # cumul = arrival time
        allowed = [v for v, t in enumerate(techs) if j["skill"] in TECH[t]["skills"]]
        rt.VehicleVar(i).SetValues([-1] + allowed)
        rt.AddDisjunction([i], DROP_PENALTY[j["priority"]])
    p = pywrapcp.DefaultRoutingSearchParameters()
    p.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    if local_search:  # False = keep OR-Tools' first plan (a strong one-pass heuristic), for comparison
        p.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        p.time_limit.seconds = seconds
    sol = rt.SolveWithParameters(p)
    if sol is None:
        raise RuntimeError("no plan found")
    routes, placed = {}, set()
    for v, t in enumerate(techs):
        i, stops = sol.Value(rt.NextVar(rt.Start(v))), []
        while not rt.IsEnd(i):
            j = js[mgr.IndexToNode(i) - 1]
            stops.append(j["job_id"])
            placed.add(j["job_id"])
            i = sol.Value(rt.NextVar(i))
        routes[t] = stops
    dropped = [j["job_id"] for j in js if j["job_id"] not in placed]
    return {"routes": routes, "dropped": dropped, "unplaced": unplaced}


def greedy(jobs, mat, techs=None):
    techs = [t["tech_id"] for t in TECHS] if techs is None else techs
    unplaced = [j["job_id"] for j in jobs if not j.get("loc_id")]
    js = _prep([j for j in jobs if j.get("loc_id")], mat)
    depot = mat["ids"].index("DEPOT")
    order = {"emergency": 0, "high": 1, "normal": 2}
    js.sort(key=lambda j: (order[j["priority"]], j["ws"], j["we"]))
    state = {t: {"at": depot, "free": SHIFT[0], "stops": []} for t in techs}
    dropped = []
    for j in js:
        best = None
        for t in techs:
            if j["skill"] not in TECH[t]["skills"]:
                continue
            s = state[t]
            arrive = s["free"] + _travel(mat, s["at"], j["node"])
            start = max(arrive, j["ws"])
            back = start + j["duration"] + _travel(mat, j["node"], depot)
            if arrive <= j["we"] and back <= SHIFT[1] and (best is None or arrive < best[1]):
                best = (t, arrive, start)
        if best is None:
            dropped.append(j["job_id"])
            continue
        t, _, start = best
        state[t].update(at=j["node"], free=start + j["duration"])
        state[t]["stops"].append(j["job_id"])
    return {"routes": {t: s["stops"] for t, s in state.items()}, "dropped": dropped, "unplaced": unplaced}


def simulate(plan, true_jobs, mat, believed=None):
    """What actually happens if techs drive this plan. true_jobs: the real facts.
    believed: the jobs the planner was given (from a reader); a stop whose believed address
    differs from the real one is a wasted trip (tech goes to the wrong house)."""
    truth = {j["job_id"]: j for j in _prep(true_jobs, mat)}
    belief = {j["job_id"]: j for j in (believed or true_jobs)}
    depot = mat["ids"].index("DEPOT")
    idx = {lid: i for i, lid in enumerate(mat["ids"])}
    m = {"jobs": len(true_jobs), "served": 0, "late": 0, "late_minutes": 0, "wrong_skill": 0, "wrong_address": 0,
         "overtime_min": 0, "drive_min": 0.0, "work_min": 0}
    for p in ("emergency", "high", "normal"):
        m[f"{p}_total"] = sum(j["priority"] == p for j in true_jobs)
        m[f"{p}_served"] = 0
    for t, stops in plan["routes"].items():
        at, clock = depot, SHIFT[0]
        for jid in stops:
            real = truth[jid]
            go = idx[belief[jid]["loc_id"]] if belief[jid].get("loc_id") else real["node"]
            clock += mat["minutes"][at][go]
            m["drive_min"] += mat["minutes"][at][go]
            at = go
            if go != real["node"]:
                m["wrong_address"] += 1
                continue
            if real["skill"] not in TECH[t]["skills"]:
                m["wrong_skill"] += 1
                continue  # tech can't do it; customer still waiting
            if clock > real["we"]:
                m["late"] += 1
                m["late_minutes"] += clock - real["we"]
            clock = max(clock, real["ws"]) + real["duration"]
            m["work_min"] += real["duration"]
            m["served"] += 1
            m[f"{real['priority']}_served"] += 1
        clock += mat["minutes"][at][depot]
        m["drive_min"] += mat["minutes"][at][depot]
        m["overtime_min"] += max(0, clock - SHIFT[1])
    m["drive_min"] = round(m["drive_min"], 1)
    m["late_minutes"] = round(m["late_minutes"], 1)
    m["overtime_min"] = round(m["overtime_min"], 1)
    return m


def schedule(plan_, jobs, mat):
    """Timetable for each tech: arrival, start and finish per stop (for display)."""
    from .company import hhmm
    js = {j["job_id"]: j for j in _prep([j for j in jobs if j.get("loc_id")], mat)}
    depot = mat["ids"].index("DEPOT")
    out = {}
    for t, stops in plan_["routes"].items():
        at, clock, rows = depot, SHIFT[0], []
        for jid in stops:
            j = js[jid]
            clock += mat["minutes"][at][j["node"]]
            start = max(clock, j["ws"])
            rows.append({"job_id": jid, "arrive": hhmm(clock), "start": hhmm(start), "finish": hhmm(start + j["duration"]),
                         "job_type": j["job_type"], "priority": j["priority"],
                         "window": f"{j['window_start']}-{j['window_end']}", "address": j.get("address", "")})
            clock, at = start + j["duration"], j["node"]
        out[t] = rows
    return out
