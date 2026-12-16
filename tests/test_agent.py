from conftest import job

from dispatch import agent, scenarios


def make_day(tiny):
    js = [job("J1", "A", "pipe_leak"), job("J2", "B", "ac_repair")]
    for j, a in zip(js, ["7023 Lupton Dr, Dallas", "9415 Larga Dr, Dallas"]):
        j["address"] = a
    return agent.Day(js, tiny, seconds=1, locate_fn=lambda a: "C" if a.startswith("3") else None)


def test_tools_fail_loudly(tiny):
    d = make_day(tiny)
    assert "error" in d.run_tool("cancel_job", {"job_id": "J99"})
    assert "error" in d.run_tool("set_tech_unavailable", {"tech_id": "Maria"})   # must be an id
    assert "error" in d.run_tool("set_window", {"job_id": "J1", "start": "18:00", "end": "19:00"})
    assert "error" in d.run_tool("add_job", {"address": "9 Nowhere", "job_type": "pipe_leak", "priority": "high",
                                             "start": "08:00", "end": "17:00"})
    assert d.find_jobs("zzz")["jobs"] == []
    assert d.changes == []


def test_changes_echo_the_job_and_replan_respects_sick_tech(tiny):
    d = make_day(tiny)
    assert d.run_tool("set_priority", {"job_id": "J1", "priority": "emergency"})["changed"]["address"].startswith("7023")
    d.run_tool("set_tech_unavailable", {"tech_id": "T6"})
    d.run_tool("set_tech_unavailable", {"tech_id": "T3"})
    d.run_tool("replan", {})
    assert d.plan["routes"].get("T6") is None and "J1" not in d.plan["dropped"]


def test_scenario_scoring(tiny):
    d = make_day(tiny)
    right = agent.Day.__new__(agent.Day)
    right.jobs, right.off = {k: dict(v) for k, v in d.jobs.items()}, set()
    scenarios.apply(right, [("cancel", "J2"), ("tech_off", "T1")])
    d.cancel_job("J2")
    assert not scenarios.score(d, right)["correct"]       # tech not marked off yet
    d.set_tech_unavailable("T1")
    assert scenarios.score(d, right)["correct"]
