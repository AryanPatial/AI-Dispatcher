from conftest import job

from dispatch import plan


def stops(p):
    return {j: t for t, s in p["routes"].items() for j in s}


def test_skill_is_respected(tiny):
    p = plan.optimise([job("J1", "A", "ac_repair"), job("J2", "B", "pipe_leak")], tiny, seconds=1)
    who = stops(p)
    assert who["J1"] in {"T1", "T2", "T6"}       # hvac techs
    assert who["J2"] in {"T3", "T4", "T6"}       # plumbing techs


def test_arrives_inside_window(tiny):
    js = [job("J1", "A", ws="14:00", we="15:00")]
    p = plan.optimise(js, tiny, seconds=1)
    assert plan.simulate(p, js, tiny)["late"] == 0 and p["dropped"] == []


def test_overloaded_day_drops_normal_not_emergency(tiny):
    # only T3/T4/T6 do plumbing; 9 x 120-minute water heaters cannot all fit in one day
    js = [job(f"N{i}", "ABC"[i % 3], "water_heater") for i in range(8)] + [job("E1", "A", "water_heater", "emergency")]
    p = plan.optimise(js, tiny, techs=["T3"], seconds=1)
    assert "E1" not in p["dropped"] and len(p["dropped"]) >= 4


def test_emergency_reached_by_11(tiny):
    js = [job("E1", "B", "outlet_repair", "emergency")]
    p = plan.optimise(js, tiny, seconds=1)
    assert plan.simulate(p, js, tiny)["late"] == 0


def test_emergency_rule_keeps_customer_window_if_they_are_out_until_afternoon(tiny):
    js = [job("E1", "B", "outlet_repair", "emergency", ws="14:30")]
    p = plan.optimise(js, tiny, seconds=1)      # must not crash with an empty window
    assert p["dropped"] == []


def test_simulate_counts_wrong_skill_and_wrong_address(tiny):
    truth = [job("J1", "A", "pipe_leak"), job("J2", "B")]
    believed = [job("J1", "A", "ac_repair"), job("J2", "C")]
    p = {"routes": {"T2": ["J1"], "T3": ["J2"]}, "dropped": []}
    m = plan.simulate(p, truth, tiny, believed=believed)
    assert m["wrong_skill"] == 1 and m["wrong_address"] == 1 and m["served"] == 0


def test_no_techs_working(tiny):
    p = plan.optimise([job("J1", "A")], tiny, techs=[])
    assert p["dropped"] == ["J1"]


def test_greedy_never_late(tiny):
    js = [job(f"J{i}", "ABC"[i % 3], ws="09:00", we="10:00") for i in range(6)]
    assert plan.simulate(plan.greedy(js, tiny), js, tiny)["late"] == 0
