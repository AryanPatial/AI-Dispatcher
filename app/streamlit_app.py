"""AI Dispatcher: read a request, plan a day, handle morning changes, see the measured results.

    .venv/bin/streamlit run app/streamlit_app.py

Free: the rules reader, both planners, the map. Buttons that call GPT or Claude say so and go
through the same spend cap.
"""
import json
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dispatch import agent, data_gen, geo, llm, plan, read, scenarios  # noqa: E402
from dispatch.company import JOB_TYPES, TECHS  # noqa: E402

llm.load_env()
RES = ROOT / "results"
st.set_page_config(page_title="AI Dispatcher", layout="wide")
NAMES = {t["tech_id"]: f"{t['tech_id']} {t['name']} ({', '.join(t['skills'])})" for t in TECHS}


@st.cache_data
def company():
    return data_gen.load(), geo.matrix(), {l["loc_id"]: l for l in geo.locations()}


days, MAT, LOCS = company()
ledger = llm.Ledger()
st.title("AI Dispatcher")
st.caption("A home-repair company in Dallas: 6 technicians, 12 job types, customer requests in plain text. "
           "AI reads the requests, OR-Tools builds the routes on real drive times (Amazon Location), and an AI "
           "agent handles morning changes. All companies, customers and requests are made up; addresses are real.")
st.sidebar.metric("API spend so far", f"${ledger.total():.2f}", help=f"cap ${ledger.cap:.2f}")
st.sidebar.markdown("**Technicians**\n\n" + "\n".join(f"- {v}" for v in NAMES.values()))


def route_view(p, jobs):
    sched = plan.schedule(p, jobs, MAT)
    pts = [{"lat": LOCS[j["loc_id"]]["lat"], "lon": LOCS[j["loc_id"]]["lon"]} for j in jobs if j.get("loc_id")]
    st.map(pd.DataFrame(pts + [{"lat": LOCS["DEPOT"]["lat"], "lon": LOCS["DEPOT"]["lon"]}]), size=60)
    cols = st.columns(3)
    for i, (t, rows) in enumerate(sched.items()):
        with cols[i % 3]:
            st.markdown(f"**{NAMES[t]}**: {len(rows)} jobs")
            if rows:
                st.dataframe(pd.DataFrame(rows)[["arrive", "finish", "job_type", "priority", "window", "address"]],
                             hide_index=True, width="stretch")
    if p["dropped"]:
        st.warning(f"Moved to tomorrow ({len(p['dropped'])}): " + ", ".join(p["dropped"]))


read_tab, plan_tab, change_tab, results_tab = st.tabs(["Read a request", "Plan a day", "Morning changes", "Results"])

with read_tab:
    sample = st.selectbox("Example from the test days (or type your own below)",
                          [j["job_id"] for d in days if d["split"] == "test" for j in d["jobs"]][:60])
    ex = next(j for d in days for j in d["jobs"] if j["job_id"] == sample)
    text = st.text_area("Customer request", ex.get("text_natural", ex["text"]), height=140)
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Keyword rules (free)**")
        st.json(read.read_rules(text))
    with c2:
        which = st.radio("AI reader", ["gpt", "claude"], horizontal=True,
                         format_func=lambda w: {"gpt": "GPT-4o-mini", "claude": "Claude Haiku 4.5 (Bedrock)"}[w])
        if st.button("Read with AI (about $0.0001 GPT / $0.001 Claude)"):
            try:
                r, usd = read.read_llm(text, which, ledger=ledger)
                st.json(r)
                loc = read.locate(r["address"])
                st.write("Skill needed:", JOB_TYPES[r["job_type"]][0] if r["job_type"] else "unknown",
                         "| on the map:", loc or "not found: a person must check the address", f"| ${usd:.5f}")
            except llm.SpendCapReached as e:
                st.error(str(e))
    st.caption(f"Known answer for this example: {ex['job_type']}, {ex['priority']}, "
               f"{ex['window_start']}-{ex['window_end']}, {ex['address']}")

with plan_tab:
    c1, c2 = st.columns(2)
    day_n = c1.selectbox("Day", [d["day"] for d in days], format_func=lambda n: f"Day {n} ({days[n - 1]['split']})")
    how = c2.radio("Planner", ["OR-Tools (5 s)", "By hand (greedy)"], horizontal=True)
    jobs = days[day_n - 1]["jobs"]
    p = plan.optimise(jobs, MAT, seconds=5) if how.startswith("OR") else plan.greedy(jobs, MAT)
    m = plan.simulate(p, jobs, MAT)
    a, b, c, d = st.columns(4)
    a.metric("Jobs done today", f"{m['served']}/{m['jobs']}")
    b.metric("Emergencies reached", f"{m['emergency_served']}/{m['emergency_total']}")
    c.metric("Late arrivals", m["late"])
    d.metric("Driving (all techs)", f"{m['drive_min'] / 60:.1f} h")
    route_view(p, jobs)

with change_tab:
    scs = {s["day"]: s for s in scenarios.build(days)}
    day_c = st.selectbox("Day ", list(scs), format_func=lambda n: f"Day {n} ({scs[n]['split']})", key="cday")
    msg = st.text_area("Message from the dispatcher", scs[day_c]["message"], height=90)
    st.caption(f"Expected changes for the scripted message: {scs[day_c]['expected'] or 'none'}")
    who = st.radio("Agent model", ["gpt", "claude"], horizontal=True, key="agent_model")
    if st.button("Run the agent (about $0.001 GPT / $0.01 Claude)"):
        state = agent.Day(days[day_c - 1]["jobs"], MAT)
        before = {t: len(s) for t, s in state.plan["routes"].items()}
        try:
            with st.spinner("Agent working (looks up jobs, makes changes, re-plans)..."):
                out = agent.run(state, msg, who, ledger=ledger)
        except llm.SpendCapReached as e:
            st.error(str(e)); st.stop()
        st.info(out["note"])
        st.dataframe(pd.DataFrame([{"tool": n, "input": json.dumps(a), "result": json.dumps(r)[:160]}
                                   for n, a, r in out["calls"]]), hide_index=True, width="stretch")
        st.write("Jobs per tech before → after:", {t: f"{before.get(t, 0)} → {len(s)}" for t, s in state.plan["routes"].items()},
                 "| off today:", sorted(state.off) or "nobody", f"| cost ${out['cost_usd']:.4f}")
        route_view(state.plan, list(state.jobs.values()))

with results_tab:
    def load(name):
        f = RES / name
        return json.loads(f.read_text()) if f.exists() else None

    st.subheader("Reading requests (test days, customer wording rewritten by Nova Pro)")
    rows = [load(f"read_{m}_{t}_test.json") for m in ("rules", "gpt", "claude") for t in ("template", "natural")]
    if any(rows):
        st.dataframe(pd.DataFrame([r for r in rows if r]), hide_index=True, width="stretch")
    st.subheader("Planning (test days, replayed on real drive times)")
    pt = load("plan_test.json")
    if pt:
        st.dataframe(pd.DataFrame(pt).T, width="stretch")
    st.subheader("Morning-change agent (test scenarios)")
    ag = [load(f"agent_{w}_test.json") for w in ("gpt", "claude")]
    if any(ag):
        st.dataframe(pd.DataFrame([r for r in ag if r]), hide_index=True, width="stretch")
