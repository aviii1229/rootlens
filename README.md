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
`requirements.txt` keeps flexible minimum versions, while `requirements-lock.txt` is the exact pinned dependency set tested on **Python 3.12.10** (Windows 11) and **`python:3.12-slim`** (Docker).

Then open <http://127.0.0.1:8000>. Wait about 15 seconds while RootLens learns what normal looks like; the status pill turns green. Then click one of the **Demo controls** to break something.

Ports used: 8000 for the dashboard, and 8101–8106 for the services.

**Configuration (`.env` / environment variables):**
Copy `.env.example` to `.env` (never commit `.env`):
- `RL_APPROVERS="name1:token1,name2:token2"`: protects `approve`, `reject`, and `Clear history` with `X-Approver-Token` (constant-time `hmac.compare_digest`; records approver name in the audit log and `/api/report`). When unset, approvals stay unprotected with a dashboard & console warning.
- `GEMINI_API_KEY`: enables the optional plain-English AI summary under Evidence (disabled when unset).
- `RL_LLM_MODEL`: Gemini model name (defaults to `gemini-3.5-flash-lite`).
- `RL_LLM_TIMEOUT`: Gemini HTTP timeout in seconds (defaults to `12`, with one retry on timeout or `5xx`/`429`).
- `RL_AI_DISABLED`: set to `1` to force the AI summary off.
- `RL_START_TIMEOUT`: per-service startup health-check timeout in seconds (defaults to `45` on Windows when unset, and `20` on macOS/Linux).
- `RL_DOCS_SOURCE`: diagram/runbook mode (`auto`, `pdf`, or `image`). Run `python -m rootlens.docsgen --images` to render `docs/architecture.png` and `docs/runbooks/RB-101.png` (requires Tesseract OCR on `PATH`).
- `RL_HOST` / `RL_NO_BROWSER`: bind address (default `127.0.0.1`; `0.0.0.0` in Compose) and `1` to skip auto-opening the browser.

Resolved incidents and approval audit records persist across restarts in `runtime/rootlens.db` (tagged with the run start timestamp) and can be wiped via **Clear history** (`POST /api/history/clear`).

**Docker (optional):**
```
docker compose up --build
```
Docker Compose builds from `python:3.12-slim` using `requirements-lock.txt` (with `tesseract-ocr`, non-root user), publishes only `127.0.0.1:8000:8000` (ports `8101–8106` stay internal), sets `RL_HOST=0.0.0.0` and `RL_NO_BROWSER=1`, mounts a named volume at `/app/runtime` so `rootlens.db` persists across `docker compose down`/`up`, and passes `.env` at run time via `env_file` (never baked into the image). Stop with `docker compose down`.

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

Run `python scripts/evaluate.py --reps 3` (runs against a temporary SQLite DB with AI disabled). It breaks the system 12 times in random order, approves each suggested fix and waits for recovery, then writes `results/evaluation.md`.

Measured on this machine (**13th Gen Intel Core i7-13650HX**, **15.7 GB RAM**, **Microsoft Windows 11 Home Single Language 10.0.26300**, **Python 3.12.10**, ~15 requests/s, seed 7):
- **Correct root cause:** `12/12` (3 reps × 4 scenarios)
- **Failure → diagnosis:** median `2.50 s`, max `2.98 s`
- **Fix approved → recovered:** median `7.21 s`, max `7.98 s`

Unit tests, which start no services and run with `python -m pytest -q`:
```
python -m pytest -q
```
The 24 tests verify:
- vector PDF and PNG image diagram parsing (`6` edges) plus missing-edge/missing-Tesseract warnings;
- PDF and PNG runbook parsing and action extraction;
- root-cause attribution (not the loudest service) for 3 fault types, deploy evidence wording, and concurrent `snapshot()`/`approve()` thread safety;
- startup port checks, `RL_START_TIMEOUT`, `.env` / `RL_APPROVERS` validation, `401` / `409` / `200` approval & `Clear history` auth, SQLite history persistence, and mocked Gemini summary (success, timeout retry, error, disabled).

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
| Read architecture diagrams and runbooks (PDFs or images) | `analyzer/knowledge.py`: parses vector PDFs (boxes, lines, arrow heads) and `.png`/`.jpg` images via OpenCV + Tesseract OCR (`RL_DOCS_SOURCE=image`), with UI warnings if edges are missing or OCR confidence is low |
| Identify the service that failed first, not just the loudest | `analyzer/engine.py`: own-fault vs dependency attribution, onset ordering and caller blame. The dashboard says explicitly when the loudest service is not the root cause. Optional `analyzer/summary.py` adds a plain-English Gemini summary without affecting diagnosis |
| Show affected services and users (blast radius) | Upstream closure from the diagram, plus distinct failed users, failed requests and per-endpoint error rates since onset |
| Suggest a fix or rollback with one click, and show what it will do before anything runs | `analyzer/remediation.py`: plan with command, steps, changes, impact and verification, plus a confirmation dialog |
| Never run a fix without the engineer's approval | `Executor.approve()` is the only execution path; HTTP `approve`/`reject`/`Clear history` require `X-Approver-Token` when `RL_APPROVERS` is set, and audit + `/api/report` persist in SQLite (`runtime/rootlens.db`) |
| Demo: at least 4 services broken on purpose | 6 services and 4 scenarios |
| Demo: time from failure to correct diagnosis | Shown on the incident card and in the report (`/api/report`) |
| Demo: suggested fix and the system recovering | Timeline: diagnosis → approval → executed → recovered, with time to recovery |

## Project layout
```
rootlens/
  config.py              demo system definition + .env / RL_APPROVERS / timeout loaders
  services/app.py        the generic microservice (JSON logs, fault behaviour)
  platform/              orchestrator (ports, Windows Job Object, start/stop/restart/deploy), loadgen, scenarios
  analyzer/              ingest, knowledge (PDF + image OCR), engine (detection + RCA + blast radius), remediation, summary (optional Gemini)
  storage.py             SQLite repository for persistent resolved incidents and audit records
  docsgen.py             generates docs/*.pdf and optional PNG images (--images)
  server.py, static/     dashboard (FastAPI + Server-Sent Events + vanilla JS)
docs/                    architecture diagram and runbooks (PDFs and optional PNGs)
documentation/           demo script (DEMO_SCRIPT.md)
scripts/check.py         one-command compileall + pytest + 60s smoke verification
scripts/evaluate.py      repeated break/diagnose/fix measurement
tests/                   unit tests
Dockerfile, docker-compose.yml, .dockerignore
requirements.txt, requirements-lock.txt, .env.example
```

## Limitations (say these honestly in the demo)
- **Image OCR targets clean box-and-arrow diagrams.** `.png`/`.jpg` diagrams and runbooks work via OpenCV + Tesseract OCR, but hand-drawn sketches, curved connectors, or low-DPI/skewed scans are not reliably supported (warnings appear in the Knowledge card if boxes/edges are missed or OCR confidence is below 70%).
- **Optional AI summary requires internet and an API key.** When `GEMINI_API_KEY` is unset or unreachable, the AI summary is omitted; it never decides the root cause, ranking, or remediation plan.
- **The demo system is small and local.** Thresholds (a 4 s window, 15 s warm-up) were tuned for it. A real deployment would read from Loki, Elasticsearch or Kafka instead of local files.
- **Only restart and rollback can be automated.** Runbooks with other actions produce a manual plan.
- **Root-cause attribution depends on services logging the dependency that failed**, which is common practice but not universal.

## Future work
- Vision-model or sketch-tolerant parsing for hand-drawn diagram images.
- Connectors for Kubernetes rollouts and real log backends.
