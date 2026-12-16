from dispatch import llm, read


def test_clean_falls_back_safely():
    r = read.clean({"job_type": "rocket_repair", "priority": "SUPER", "window_start": "18:00", "window_end": "07:00"})
    assert r["job_type"] is None and r["priority"] == "normal"
    assert (r["window_start"], r["window_end"]) == ("08:00", "17:00")


def test_rules_reader_basics():
    r = read.read_rules("Caller Ann at 7023 Lupton Dr, Dallas. Says the fridge is not cooling. "
                        "Availability: between 1 and 3. Callback 271-555-3903.")
    assert r["job_type"] == "appliance_repair"        # not AC
    assert (r["window_start"], r["window_end"]) == ("13:00", "15:00")
    assert r["address"].startswith("7023 Lupton Dr")
    assert read.read_rules("Outlet is smoking! 1 Main St, Dallas")["priority"] == "emergency"


def test_llm_reader_parses_fenced_json(monkeypatch):
    monkeypatch.setattr(llm, "call", lambda *a, **k: ('```json\n{"job_type": "toilet_repair", "priority": "high", '
                                                      '"window_start": "12:00", "window_end": "17:00", '
                                                      '"address": "1 Main St"}\n```', 0.001))
    r, usd = read.read_llm("x", "gpt")
    assert r["job_type"] == "toilet_repair" and r["priority"] == "high" and usd == 0.001
