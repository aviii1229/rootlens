"""Dashboard + API. Start everything with:  python -m rootlens"""
import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from rootlens.config import DOCS_DIR, get_approvers, verify_approver_token
from rootlens.runtime import Runtime

STATIC = Path(__file__).parent / "static"
rt: Runtime | None = None


@asynccontextmanager
async def lifespan(app):
    global rt
    if not get_approvers():
        print("WARNING: RL_APPROVERS is not set - approval not protected!", file=sys.stderr, flush=True)
    rt = Runtime()
    rt.start()
    try:
        yield
    finally:
        rt.stop()


app = FastAPI(title="RootLens", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/docs-files", StaticFiles(directory=DOCS_DIR), name="docs")


def _json(obj):
    return json.dumps(obj, default=str)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/state")
def state():
    return json.loads(_json(rt.state()))


@app.get("/api/stream")
async def stream(request: Request):
    async def gen():
        while not rt._stop.is_set() and not await request.is_disconnected():
            yield f"data: {_json(rt.state())}\n\n"
            await asyncio.sleep(0.5)
    return StreamingResponse(gen(), media_type="text/event-stream")


def _require_approver(x_approver_token: str | None) -> str:
    approvers = get_approvers()
    if not approvers:
        return "on-call engineer"
    name = verify_approver_token(x_approver_token, approvers)
    if not name:
        raise HTTPException(401, "Unauthorized: missing or invalid X-Approver-Token.")
    return name


@app.post("/api/plan/{plan_id}/approve")
def approve(plan_id: str, x_approver_token: str | None = Header(default=None, alias="X-Approver-Token")):
    approver = _require_approver(x_approver_token)
    ok, msg = rt.executor.approve(plan_id, approver=approver)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True, "message": msg}


@app.post("/api/plan/{plan_id}/reject")
def reject(plan_id: str, x_approver_token: str | None = Header(default=None, alias="X-Approver-Token")):
    approver = _require_approver(x_approver_token)
    ok, msg = rt.executor.reject(plan_id, approver=approver)
    return {"ok": ok, "message": msg}


@app.post("/api/incident/dismiss")
def dismiss_incident(x_approver_token: str | None = Header(default=None, alias="X-Approver-Token")):
    approver = _require_approver(x_approver_token)
    ok, msg = rt.executor.dismiss(approver=approver)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True, "message": msg}


@app.post("/api/break/{scenario}")
def break_it(scenario: str):
    if rt.engine.incident is not None:
        raise HTTPException(409, "Resolve the open incident first.")
    try:
        rt.break_system(scenario)
    except KeyError:
        raise HTTPException(404, f"unknown scenario {scenario}")
    return {"ok": True}


@app.post("/api/history/clear")
def clear_history(x_approver_token: str | None = Header(default=None, alias="X-Approver-Token")):
    approver = _require_approver(x_approver_token)
    rt.clear_history()
    return {"ok": True, "message": f"History cleared by {approver}."}


def _t(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3] if ts else "-"


def _run_t(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"


@app.get("/api/report", response_class=PlainTextResponse)
def report():
    s = rt.state()
    incs = s["resolved"] + ([s["incident"]] if s["incident"] else [])
    out = ["# RootLens incident report", f"Generated {datetime.now():%Y-%m-%d %H:%M:%S}", ""]
    out += ["| # | Run | Injected failure | Diagnosed root | Correct | Failure -> diagnosis (s) | Fix | Fix -> recovered (s) |",
            "|---|---|---|---|---|---|---|---|"]
    for n, i in enumerate(incs, 1):
        root_col = i["root"]
        if i.get("status") == "cleared without action":
            root_col = f"{root_col} (cleared without fix)"
        elif i.get("status") == "dismissed":
            root_col = f"{root_col} (dismissed)"
        out.append(f"| {n} | {_run_t(i.get('run_started_at'))} | {i.get('injected', {}).get('scenario', '-')} | "
                   f"{root_col} | {'yes' if i.get('correct') else 'no' if 'correct' in i else '-'} | "
                   f"{i.get('time_to_diagnosis_s', '-')} | {(i.get('plan') or {}).get('command') or '-'} | "
                   f"{i.get('time_to_recovery_s', '-')} |")
    for n, i in enumerate(incs, 1):
        out += ["", f"## Incident {n}: {i['root']} ({i['status']}, run {_run_t(i.get('run_started_at'))})", "", "Evidence:"]
        out += [f"- {e}" for e in i["evidence"]]
        if i.get("ai_summary"):
            model = i.get("ai_model") or "gemini"
            out += ["", f"AI summary (generated by {model}): {i['ai_summary']}"]
        b = i["blast"]
        out += ["", f"Blast radius: services {', '.join(b['affected_services']) or 'none'}; "
                    f"{b['users_affected']} users affected; {b['failed_requests']} failed requests", "", "Timeline:"]
        out += [f"- {_t(e['ts'])} {e['text']}" for e in i["timeline"]]
    out += ["", "## Approval audit"] + [
        f"- {_t(a['ts'])} [run {_run_t(a.get('run_started_at'))}] {a['decision']} "
        f"{a.get('command') or ('incident ' + str(a.get('incident')) if a['decision'] == 'dismissed' else a['plan'])} "
        f"by {a['by']}"
        for a in s["audit"]
    ]
    return "\n".join(out)
