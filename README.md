# AI Dispatcher (Field Operations)

A home-repair company in Dallas gets job requests as plain text ("my AC is blowing warm air, I'm home
after 2:30, 7023 Lupton Dr"). Every morning a dispatcher has to turn them into jobs, decide which
technician goes where and in what order, and then handle changes ("Carlos is sick, the Ferndale job is
now an emergency").

This project does that in three steps:

1. **Read**: an AI turns each request into a job: job type (so the skill and the standard
   time), priority, time window and address. Amazon Location turns the address into a map point.
2. **Plan**: OR-Tools builds every technician's route on **real Dallas drive times** from Amazon
   Location, respecting skills, the customer's arrival window, the 17:00 end of day, and a company rule
   that emergencies are reached by 11:00.
3. **Change**: an AI agent reads the dispatcher's morning message, makes the changes with tools, and
   re-runs the optimiser. It can only change jobs and technicians; only OR-Tools builds routes.

It runs locally (with a Streamlit app) and on AWS (API Gateway → Lambda → Bedrock + Amazon Location →
Step Functions + OR-Tools → DynamoDB).

**Headline (20 test days, 750 jobs, replayed on real drive times):** the optimiser completed **93.2%** of
jobs vs **64.8%** for a by-hand style dispatcher. That is about 10 more jobs a day with the same 6
technicians, at 18.1 vs 24.8 minutes of driving per job, with every emergency reached and no late
arrivals. When the plans were built from what each reader understood from the customer's own words,
Claude's reading lost only 1 job against perfect information, with no technician sent without the
right skill; the keyword rules missed 4 emergencies and sent 11 technicians to jobs they couldn't do.

---

## What is real and what is made up

- **Real:** the 80 customer addresses and the depot (random points in Dallas snapped to real street
  addresses by Amazon Location reverse geocoding), and the drive times between all of them (81 × 81 =
  6,561 pairs from Amazon Location's route matrix, car, fetched once).
- **Made up:** the company, the 6 technicians and their skills, the 12 job types and standard times,
  and all 1,115 job requests (30 days, 34–40 a day). Every request has a known right answer, which is
  what makes scoring possible.
- **Customer wording:** each request was first written from templates, then **rewritten by Amazon Nova
  Pro** the way a customer would text it (see "Why two versions of the text").

## The company

| Technician | Skills |
|---|---|
| T1 Maria | HVAC, electrical |
| T2 Carlos | HVAC |
| T3 Priya | plumbing |
| T4 James | plumbing, appliances |
| T5 Wei | electrical, appliances |
| T6 Aisha | HVAC, plumbing |

12 job types (for example `ac_repair` HVAC 90 min, `water_heater` plumbing 120 min, `outlet_repair`
electrical 45 min, `appliance_repair` 75 min). Shift 08:00–17:00 from one depot. Priorities: emergency
(danger now: never dropped, reached by 11:00 if the customer is available then), high (asked for today),
normal (may move to tomorrow if the day is full).

## How it works

| File | What it does |
|---|---|
| `dispatch/geo.py` | real addresses (reverse geocoding) and the drive-time matrix (Amazon Location); straight-line guess for comparison; adding new addresses |
| `dispatch/company.py` | technicians, job types, standard times, priorities, drop costs |
| `dispatch/data_gen.py` | 30 days of requests with known answers (seed 7); days 1–10 dev, 11–30 test |
| `scripts/rewrite_requests.py` | Nova Pro rewrites each request in customer language; address and times must be copied exactly |
| `dispatch/read.py` | three readers (keyword rules, GPT-4o-mini, Claude Haiku 4.5) + geocoding the address |
| `dispatch/plan.py` | OR-Tools routing with time windows, skills and drop costs; greedy baseline; a simulator that replays any plan on real drive times with the true job facts |
| `dispatch/agent.py` | the morning-change agent: 8 tools (find_jobs, list_techs, set_tech_unavailable, cancel_job, set_priority, set_window, add_job, replan) on OpenAI and Bedrock |
| `dispatch/scenarios.py` | 30 scripted morning messages with the exact expected changes |
| `scripts/evaluate_*.py` | reading, planning and agent scores |
| `aws/` | deploy, handlers, smoke test, teardown |
| `app/streamlit_app.py` | the UI |

### The optimiser (OR-Tools)

Vehicle routing with time windows: each technician starts and ends at the depot; the solver chooses
which technician does each job and in what order. Rules: a job only goes to a technician with the
right skill; the technician must arrive inside the customer's window; everyone is back by 17:00.
When a day is too full, a job can be "dropped" (moved to tomorrow) at a cost: 400 for normal, 2,000 for
high, 1,000,000 for emergency, so emergencies are only dropped if impossible. Goal: least driving
plus drop costs. It builds a first plan (cheapest-arc), then improves it for 5 seconds (guided local
search). 15 seconds gave the same results on the 3 dev days I tried.

### The simulator

Every plan is replayed with the **true** job facts and **real** drive times, whatever the planner
believed. A tech sent to a job without the right skill counts as a wrong-skill visit (not served). If
the plan sends a tech before the customer's real window, the tech waits until the window opens, which
is what makes a misread window expensive. Arriving after the window counts as late.

## Results

### 1. Planning (true jobs, real drive times)

| Planner | Dev: jobs done | Test: jobs done | Emergencies reached (test) | High-priority done (test) | Late | Overtime | Driving per job done (test) |
|---|---|---|---|---|---|---|---|
| By hand (greedy) | 67.9% | 64.8% (486/750) | 91/91 | 252/262 | 0 | 0 | 24.8 min |
| OR-Tools, first plan only | 92.9% | 89.9% (674/750) | 91/91 | 255/262 | 0 | 0 | 18.3 min |
| **OR-Tools + 5 s improvement** | **95.1%** | **93.2% (699/750)** | 91/91 | 257/262 | 0 | 0 | 18.1 min |

The greedy baseline is a sensible dispatcher rule (emergencies first, then by window; each job to the
qualified technician who can arrive earliest), not a straw man. It loses because it fills each
technician's day in arrival order and leaves gaps; the optimiser reorders whole routes.

### 2. Do you need real drive times?

OR-Tools planned on a straight-line guess, then replayed on real drive times:

| Planned with | Test: jobs done | Late | Overtime |
|---|---|---|---|
| Real drive times (Amazon Location) | 93.2% | 0 | 0 |
| Straight line at 40 km/h | 91.9% (−10 jobs) | 1 | 16.7 min |
| Straight line at 30 km/h (cautious) | 88.0% (−39 jobs) | 1 | 0.9 min |

Real Dallas drives took 0.82× the 40 km/h guess on the median pair, but from 0.63× to 1.22× (10th to
90th percentile). A fast guess makes techs late and work overtime; a cautious guess wastes capacity.
Real drive times avoid both.

### 3. Reading the requests

Scored on test (750 requests). "Template" is the generator's wording; "customer" is the Nova Pro
rewrite (548 of 750 passed the copy check; only those are scored on that row).

| Reader | Text | All fields right | Job type | Priority | Window | Address found | Emergencies caught | Cost (750) |
|---|---|---|---|---|---|---|---|---|
| Keyword rules | template | 86.7% | 97.3% | 89.2% | 100% | 100% | 100% | $0 |
| Keyword rules | customer | 63.9% | 93.6% | 67.9% | 100% | 100% | **92.2%** | $0 |
| GPT-4o-mini | template | 88.1% | 98.0% | 90.9% | 99.2% | 100% | 100% | $0.09 |
| GPT-4o-mini | customer | **83.2%** | 98.2% | 85.2% | 99.3% | 100% | 100% | $0.10 |
| Claude Haiku 4.5 | customer | 76.6% | 99.1% | 77.9% | 99.6% | 100% | 100% | $0.82 |

(Claude on template text was measured on dev only, 89.3%, to save budget.)

- **The rules collapse on customer wording** (86.7% → 63.9%), mostly on priority, and miss 8% of
  emergencies. They were written by the same person who wrote the templates, so their template score
  is flattering. That is why the rewrite exists.
- **Priority is the hard field** for every reader. Job type, window and address are near-perfect.
- Address → map point → known location worked 100% of the time once the generator bugs were fixed.

### 4. End to end: plans built from what each reader understood (test)

| Plan built from | Jobs done | Emergencies reached | Wrong-skill visits | Late | Overtime |
|---|---|---|---|---|---|
| The true jobs (perfect reading) | 699 | 91/91 | 0 | 0 | 0 |
| Keyword rules | 690 | **87/91** | 11 | 3 | 92 min |
| GPT-4o-mini | 697 | 91/91 | 2 | 6 | 117 min |
| **Claude Haiku 4.5** | **698** | 91/91 | **0** | 2 | 0 |

**Field accuracy is not the business result.** GPT got more fields right than Claude (83.2% vs 76.6%),
but Claude's mistakes were mostly high-vs-normal priority, which rarely matters when there is room in
the day. GPT's few window and job-type mistakes were costlier: a misread window ("13:00–15:00" read as
"any time") sends a tech too early, and the wait pushes the rest of the route into overtime.

### 5. The morning-change agent

30 scripted messages (1–3 changes each, or none). Correct only if the final day matches exactly:
every asked change made, nothing else touched.

| Agent | Dev (10) | Test (20) | Tool calls per message | Cost per message |
|---|---|---|---|---|
| GPT-4o-mini | 7/10 | **19/20** | 4.5 | $0.0008 |
| Claude Haiku 4.5 | 9/10 | **19/20** | 4.3 | $0.0097 |

Both test misses were the same message: "squeeze in a fridge repair … today please" was added as
normal, not high. On the 2 "no change needed" messages, both agents correctly changed nothing.

**What changed during dev (prompt v1 → v2):** on the first dev run GPT got 5/10. It invented window
ends ("after 2:30" became 14:30–16:00) and, after a misspelled search found nothing, changed the
priority of a *different* job. Fixes: the same time and priority rules the reader uses; every change
tool now echoes the address of the job it changed; an empty search says so instead of returning
nothing. GPT went to 8/10 on dev, then 7/10 after the priority-rule change below, and 19/20 on test.
Claude got 9/10 on dev both times.

A second dev fix: GPT marked 122 of 203 normal requests as "high" (every request is for a visit
today, and it read that as urgent). Adding "every request is for today, so that alone doesn't make it
high" took GPT's priority accuracy on template text from 63.0% to 89.9% on dev.

## AWS (deployed and smoke-tested)

```
POST /requests ─► API Gateway (IAM-signed only, 2 req/s) ─► Lambda dd-api
                  Claude reads the text · Amazon Location geocodes the address
                  (a brand-new address becomes a new location) · job saved in DynamoDB dd_jobs
Step Functions dd-plan-day {"day": n}:
   dd-matrix  Amazon Location route matrix, only for new locations (S3 company/matrix.json)
   dd-solve   OR-Tools (packaged in the Lambda zip, 28 MB)
   dd-save    plan → DynamoDB dd_plans
POST /changes ─► dd-api starts dd-agent in the background (202 + change_id)
                 Claude agent with the same tools → job changes + new plan saved
GET /plans/{day}, GET /changes/{id}
```

- **Smoke test** (`aws/smoke_test.py`, day 32): 10 real test-day requests in customer wording + 1 at
  a brand-new address. 8 of 10 read correctly (type, priority and place). The new address became
  location N081 with its own drive times. The plan workflow succeeded (11 jobs on 3 technicians). Then
  "Maria called in sick today. Also the customer on Barcelona Pl cancelled." The agent called
  list_techs, find_jobs, set_tech_unavailable, cancel_job, replan; Maria ended with no jobs and the job was
  cancelled ($0.0099). An unsigned request got 403. 46 seconds for the whole test.
- **OR-Tools on Lambda:** the Linux ARM wheels (ortools, protobuf, absl-py, immutabledict) are 93 MB
  unzipped and 28 MB zipped, under Lambda's limits. The routing solver doesn't need numpy or pandas.
- **Spend cap on AWS:** a counter row in DynamoDB; past $1.00, no model is called (a request is saved as
  NEEDS_REVIEW). The agent Lambda is not retried automatically, so a failure never pays twice.
- **Least privilege:** 3 Lambda roles. Only the agent and matrix roles may call the route matrix; only
  the API and agent roles may call Bedrock; S3 access is limited to `company/*`.
- **Not built:** a nightly schedule. The plan workflow is started on demand (one EventBridge Scheduler
  rule would do it; it wasn't built or tested, so it isn't claimed).

```bash
# one time: Linux ARM wheels for the Lambda zip
.venv/bin/pip download --platform manylinux_2_28_aarch64 --platform manylinux2014_aarch64 --python-version 3.12 \
  --only-binary=:all: --no-deps -d build/wheels ortools protobuf absl-py immutabledict
for w in build/wheels/*.whl; do .venv/bin/python -m zipfile -e $w build/lambda/; done
cd aws && python deploy.py && python smoke_test.py 33
python teardown.py     # deletes everything
```

## Cost

| What | Cost |
|---|---|
| Amazon Location: about 6,700 route pairs + 443 distinct geocodes + about 125 reverse geocodes | inside the 3-month free trial (10,000 route pairs and 20,000 geocodes a month) |
| Nova Pro rewriting 1,115 requests (+ Nova Lite first attempt) | $0.85 (AWS credits) |
| Claude on Bedrock (reading + agent, dev and test) | $2.53 (AWS credits) |
| GPT-4o-mini (reading + agent, dev and test) | $0.41 (OpenAI) |
| AWS smoke tests (Lambda spend counter) | $0.06 |

One request read by Claude: about $0.001. One morning change by the Claude agent: about $0.01.

## Run it locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# .env: OPENAI_API_KEY=...  AWS_REGION=us-east-2  SPEND_CAP_USD=4.50   (AWS keys in ~/.aws)
.venv/bin/python -m dispatch.geo          # addresses + drive times (already in data/, fetched once)
.venv/bin/python -m dispatch.data_gen     # 30 days of requests
.venv/bin/python scripts/evaluate_plan.py --split dev
.venv/bin/streamlit run app/streamlit_app.py
.venv/bin/python -m pytest                # 16 tests, no API calls
```

The app has four tabs: **Read a request** (free rules reader; a button for GPT or Claude), **Plan a
day** (OR-Tools or greedy, with a map and each technician's timetable), **Morning changes** (type a
message, watch the agent's tool calls and the new plan) and **Results**.

## Limits and honest notes

- The company and the requests are made up; only the addresses and drive times are real.
- Drive times are one fixed snapshot, with no rush-hour traffic. Real days have traffic, no-shows and
  jobs that run long; the simulator has none of that.
- All morning changes happen before the day starts. Changes in the middle of the day (a tech already
  on the road) are not handled.
- Nova Pro's rewrites passed an exact address-and-times check, and I read 40 by hand with no changed
  facts, but some rewrites state urgency more plainly than real customers would ("it's not an
  emergency, but I'd like it today"). 27% failed the check and keep template wording; they are left out
  of the customer-wording scores.
- Some generated labels are debatable (a "burst pipe, no rush" is labeled normal). That caps every
  reader's priority score.
- When the replay sends a tech before the customer's window, the tech waits; a real tech might do
  another job first. This makes misread windows look somewhat worse than they would be.
- OR-Tools with a time limit is not perfectly repeatable; results can move by a job or two.
- The agent scenarios were written from templates by me; real dispatcher messages would be messier.
