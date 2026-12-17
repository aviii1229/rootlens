# RootLens: find out why a system crashed

**RootLens** is an assistant for the on-call engineer. It reads live logs from several services at once, plus the team's architecture diagram and runbooks (as PDFs). From these it:

- finds the service that **failed first**, not just the one producing the most errors;
- shows the **blast radius**, meaning the other services, users and endpoints affected;
- suggests a **fix or rollback** taken from the matching runbook, and shows exactly what it will do;
- runs the fix **only after the engineer approves it**.

It ships with a demo system of 6 services that you can break in 4 different ways.

Built for Kaya hackathon problem statement **PS5**.

---

## Quick start

You need **Python 3.10 or newer** installed. No Docker and no cloud account are needed.

**Windows:** double-click `run.bat`. The first run installs everything into `.venv`.

**macOS/Linux:** run `./run.sh`

**Manual install:**
```
python -m venv .venv
.venv\Scripts\activate        (Windows)   |   source .venv/bin/activate   (macOS/Linux)
pip install -r requirements.txt
python -m rootlens
```

Then open <http://127.0.0.1:8000>. Wait about 15 seconds while RootLens learns what normal looks like; the status pill turns green. Then click one of the **Demo controls** to break something.

Ports used: 8000 for the dashboard, and 8101–8106 for the services.

Optional environment variable `RL_START_TIMEOUT` sets the per-service startup health-check timeout in seconds (defaults to `45` on Windows when unset, and `20` on macOS/Linux).

Optional environment variable `RL_DOCS_SOURCE` controls diagram/runbook loading (`auto`, `pdf`, or `image`). Run `python -m rootlens.docsgen --images` to render `docs/architecture.png` and `docs/runbooks/RB-101.png` for the OCR path (requires Tesseract OCR installed and on `PATH`).

To protect fix approvals and rejections with an `X-Approver-Token` header, copy `.env.example` to `.env` and set `RL_APPROVERS="name1:token1,name2:token2"` (names and tokens must not contain `:` or `,`). When `RL_APPROVERS` is unset, RootLens logs a startup warning and shows a banner in the dashboard.

Optional AI incident summaries are disabled by default; set `GEMINI_API_KEY` in `.env` (and optionally `RL_LLM_MODEL`, defaulting to `gemini-3.5-flash-lite`) to enable them. Set `RL_AI_DISABLED=1` to force them off.

**Docker (optional):**
```
docker compose up --build
```
Docker Compose builds from `python:3.12-slim` (with `tesseract-ocr`, non-root user), publishes only `127.0.0.1:8000:8000` (ports `8101–8106` stay internal), sets `RL_HOST=0.0.0.0` and `RL_NO_BROWSER=1`, mounts a named volume at `/app/runtime` so `rootlens.db` persists across `docker compose down`/`up`, and passes `.env` at run time via `env_file` (never baked into the image). Stop with `docker compose down`.

---

## What happens

```
 load generator ─► gateway ─► auth
                      │  └──► orders ─► inventory
                      └─────► inventory   └─► payments ─► ledger

 each service ─► runtime/logs/<service>.log  (JSON lines)
                         │
          RootLens  ◄────┘  tails all 6 streams at once (one thread each)
             ├─ reads docs/architecture.pdf  → who calls whom
             ├─ reads docs/runbooks/*.pdf    → known problems and fixes
             ├─ detects anomalies against a learned baseline (errors, latency, silence, unreachable)
             ├─ ranks candidate root causes
             ├─ computes the blast radius (upstream services, users, endpoints)
             └─ proposes a fix → engineer approves → executes → verifies recovery
```

**The analyzer is blind to the demo machinery.** It never reads the config file, the scenario that was triggered, or the orchestrator's state. Its only inputs are the log files and the PDFs. The time of each injected failure is recorded in a separate file, `runtime/chaos_events.jsonl`. That file is used only to *measure* time-to-diagnosis and correctness afterwards.

### How the root cause is chosen (not just the loudest service)

Each service logs whether a failure was **its own** fault (an exception, its own slow work, a database pool error) or was **caused by a named dependency** (`dependency=payments, dep_error=upstream_5xx`). Every anomalous service gets a score made of four parts:

| Signal | Weight |
|---|---|
| Share of its bad requests that are its own fault (a service that is silent or unreachable counts as 100%) | 0.50 |
| It does **not** blame a dependency that is itself anomalous | 0.20 |
| How early its first bad request started (request start time, computed as log time minus latency) | 0.15 |
| How many of its callers (from the diagram) blame it | 0.15 |

An incident is declared when the top score is at least 0.65, leads the next candidate by at least 0.2, and stays on top for 2 checks in a row (checks run every 0.5 s).

There are two edge cases worth knowing:

- A silent service whose callers can still reach it is treated as **idle**, not broken. It is just starved of traffic by a failure further up.
- A service whose callers get **connection refused** is flagged immediately as unreachable, without waiting for it to go silent.

### The fix is never run without approval
- The fix plan is rebuilt while the evidence changes. Approving an **outdated plan id is refused**, so you always approve what you actually saw.
- The UI asks you to confirm, showing the exact command, what it changes, and its impact.
- **Reject** runs nothing.
- Every approval and rejection is recorded in an audit log, which appears in the report.
- Recovery is verified: the incident closes only when the root service is no longer anomalous **and** the gateway error rate stays below 5% for 5 seconds.

---

## The four failure scenarios

| Scenario | What breaks | Why it's tricky | Suggested fix (from runbook) |
|---|---|---|---|
| Bad deploy: payments v2.0.0 | Most charges raise `KeyError` | Orders and gateway log more errors than payments | RB-101 → `rollback payments --to 1.4.2` |
| Inventory DB pool exhausted | Inventory returns 503 after 1 s | Two paths fail (browse and checkout) | RB-102 → `restart inventory` |
| Ledger slow disk | Ledger gets slow but **logs no errors** | The root logs only warnings and latency; payments times out | RB-103 → `restart ledger` |
| Auth crash | The process is killed and leaves no log line | The root says nothing at all; everything downstream goes idle | RB-104 → `restart auth` |

Runbooks RB-105 (an outage at the external payment provider) and RB-106 (a generic gateway error) are deliberate distractors. RB-105 is about payments too, but tells you not to roll back.

---

## Measured results

Run `python scripts/evaluate.py --reps 3`. It breaks the system 12 times in random order, approves each suggested fix and waits for recovery, then writes `results/evaluation.md`.

The results from my test machine (Linux, Python 3.13, about 15 requests/s) are in `results/evaluation.md`. **Re-run it on your own laptop**, and quote your own numbers and hardware in the demo.

Unit tests, which start no services and take about 1 s:
```
python -m pytest -q
```
They check that:
- the diagram PDF parses to the exact topology;
- the runbooks parse correctly;
- the root cause is correct and is not the loudest service, for 3 fault types, with the right fix plan;
- a stale or unknown plan id is refused, Reject runs nothing, and only an approved plan executes.

---

## Checks

Run the full verification suite with one command:
```
python scripts/check.py
```
It exits non-zero on any failure and runs three checks in sequence:
1. Byte-compiles all `.py` files (`python -m compileall -q rootlens scripts tests`).
2. Runs the unit test suite (`python -m pytest -q`).
3. Performs a 60-second end-to-end smoke run: starts `Runtime`, waits for warm-up, injects `inventory-db-pool`, asserts the diagnosed root is `inventory`, and stops cleanly.

---

## Mapping to the PS5 requirements

| PS5 requirement | Where it is met |
|---|---|
| Read live log streams from several services at the same time | `analyzer/ingest.py`: one tailing thread per `*.log`, new streams discovered automatically |
| Read architecture diagrams and runbooks (PDFs or images) | `analyzer/knowledge.py`: parses the vector diagram PDF (boxes, lines, arrow heads) into a dependency graph, and runbook PDFs into fields with TF-IDF retrieval. **Only PDFs are supported**; images are not (see Limitations) |
| Identify the service that failed first, not just the loudest | `analyzer/engine.py`: own-fault vs dependency attribution, onset ordering and caller blame. The dashboard says explicitly when the loudest service is not the root cause |
| Show affected services and users (blast radius) | Upstream closure from the diagram, plus distinct failed users, failed requests and per-endpoint error rates since onset |
| Suggest a fix or rollback with one click, and show what it will do before anything runs | `analyzer/remediation.py`: plan with command, steps, changes, impact and verification, plus a confirmation dialog |
| Never run a fix without the engineer's approval | `Executor.approve()` is the only code path that executes anything; it is covered by tests |
| Demo: at least 4 services broken on purpose | 6 services and 4 scenarios |
| Demo: time from failure to correct diagnosis | Shown on the incident card and in the report (`/api/report`) |
| Demo: suggested fix and the system recovering | Timeline: diagnosis → approval → executed → recovered, with time to recovery |

## Project layout
```
rootlens/
  config.py              demo system definition (used only to run the demo; not read by the analyzer)
  services/app.py        the generic microservice (JSON logs, fault behaviour)
  platform/              orchestrator (start/stop/restart/deploy), load generator, scenarios
  analyzer/              ingest, knowledge (PDFs), engine (detection + RCA + blast radius), remediation
  docsgen.py             generates docs/architecture.pdf and docs/runbooks/*.pdf
  server.py, static/     dashboard (FastAPI + Server-Sent Events + vanilla JS)
docs/                    the PDFs the analyzer reads
scripts/evaluate.py      repeated break/diagnose/fix measurement
tests/                   unit tests
```

## Limitations (say these honestly in the demo)
- **Images are not supported.** Diagrams must be vector PDFs with labelled boxes and arrows, and runbooks must be text PDFs. A scanned image would need OCR or a vision model; that is listed under future work.
- **The demo system is small and local.** Thresholds (a 4 s window, 15 s warm-up) were tuned for it. A real deployment would read from Loki, Elasticsearch or Kafka instead of local files.
- **Only restart and rollback can be automated.** Runbooks with other actions produce a manual plan.
- **Root-cause attribution depends on services logging the dependency that failed**, which is common practice but not universal.

## Future work
- OCR or a local vision model to read diagram images.
- An optional LLM to write the incident summary (the diagnosis itself stays deterministic).
- Connectors for Kubernetes rollouts and real log backends.
