"""One generic microservice; its identity comes from environment variables.

    RL_SERVICE  service name (gateway, auth, orders, inventory, payments, ledger)
    RL_VERSION  deployed version
    RL_LOG_DIR  where to write <service>.log (JSON lines)

Every handled request writes exactly one JSON log line. Failures caused by a
dependency are logged as kind="dependency_error" with the dependency's name, the
way real services log "upstream X returned 503".
"""
import json
import os
import random
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from rootlens.config import (CALL_TIMEOUTS, DEFAULT_TIMEOUT, GATEWAY_ROUTES,
                             SERVICES)

NAME = os.environ.get("RL_SERVICE", "gateway")
VERSION = os.environ.get("RL_VERSION", "0.0.0")
LOG_DIR = Path(os.environ.get("RL_LOG_DIR", "runtime/logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

_log_lock = threading.Lock()
_log_file = open(LOG_DIR / f"{NAME}.log", "a", encoding="utf-8", buffering=1)


def log(level: str, msg: str, **fields):
    rec = {"ts": round(time.time(), 4), "service": NAME, "version": VERSION,
           "level": level, "msg": msg, **fields}
    with _log_lock:
        _log_file.write(json.dumps(rec) + "\n")


class InternalError(Exception):
    def __init__(self, kind: str, msg: str, status: int = 500):
        super().__init__(msg)
        self.kind, self.status = kind, status


class DependencyError(Exception):
    def __init__(self, dep: str, kind: str, detail: str):
        super().__init__(detail)
        self.dep, self.kind = dep, kind


# ---- fault state (set through /admin/chaos; cleared by a restart) ----
chaos = {"mode": None}
_rng = random.Random()
_client = httpx.Client()


def self_work():
    """The service's own work. Faults that originate here are the root cause."""
    mode = chaos["mode"]
    if NAME == "payments" and VERSION.startswith("2."):
        # Bad release: a refactor dropped the default currency.
        if _rng.random() < 0.65:
            raise InternalError("unhandled_exception",
                                "KeyError: 'currency' in charge_card() payments/charge.py:88")
    if mode == "db_pool_exhausted":
        time.sleep(1.0)
        raise InternalError("db_pool_exhausted",
                            "could not acquire DB connection: pool exhausted (max=10, waiting=37)", 503)
    if mode == "slow_disk":
        delay = 1.3 + _rng.random() * 0.4
        time.sleep(delay)
        log("WARN", f"slow fsync on /data/ledger.wal took {int(delay * 1000)} ms")
        return
    time.sleep(0.004 + _rng.random() * 0.012)


def call(dep: str, user: str, rid: str, op: str):
    port = SERVICES[dep]["port"]
    timeout = CALL_TIMEOUTS.get((NAME, dep), DEFAULT_TIMEOUT)
    try:
        r = _client.post(f"http://127.0.0.1:{port}/handle",
                         params={"user": user, "rid": rid, "op": op}, timeout=timeout)
    except httpx.ConnectError:
        raise DependencyError(dep, "connection_refused",
                              f"connect to {dep}:{port} failed: connection refused")
    except httpx.TimeoutException:
        raise DependencyError(dep, "timeout",
                              f"call to {dep} timed out after {int(timeout * 1000)} ms")
    if r.status_code >= 500:
        raise DependencyError(dep, "upstream_5xx", f"{dep} returned HTTP {r.status_code}")


def run_request(endpoint: str, deps: list, user: str, rid: str, route: str):
    t0 = time.perf_counter()
    status, fields = 200, {}
    try:
        self_work() if NAME != "gateway" else None
        for dep in deps:
            call(dep, user, rid, route)
        msg = "request ok"
    except DependencyError as e:
        status = 504 if e.kind == "timeout" else 502
        msg = str(e)
        fields = {"kind": "dependency_error", "dependency": e.dep, "dep_error": e.kind}
    except InternalError as e:
        status, msg = e.status, str(e)
        fields = {"kind": e.kind}
    latency = (time.perf_counter() - t0) * 1000
    log("ERROR" if status >= 500 else "INFO", msg, endpoint=endpoint, status=status,
        latency_ms=round(latency, 1), user=user, request_id=rid, **fields)
    return status


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log("INFO", f"service started version={VERSION}", event="start")
    try:
        yield
    finally:
        log("INFO", "service stopping (graceful shutdown)", event="stop")


app = FastAPI(title=f"rootlens-{NAME}", lifespan=lifespan)


@app.get("/health")
def health():
    return {"service": NAME, "version": VERSION, "chaos": chaos["mode"]}


@app.post("/admin/chaos")
def set_chaos(mode: str = Query(...)):
    chaos["mode"] = None if mode == "none" else mode
    return {"service": NAME, "chaos": chaos["mode"]}


@app.post("/handle")
def handle(user: str = "anon", rid: str = "", op: str = ""):
    deps = SERVICES[NAME]["deps"]
    if NAME == "orders":
        deps = ["inventory", "payments"]
    route = op or "/"
    status = run_request(f"/{NAME}{route}", deps, user, rid, route)
    return JSONResponse({"status": status}, status_code=status)


if NAME == "gateway":
    def _route(path):
        def endpoint(user: str = "anon"):
            rid = uuid.uuid4().hex[:12]
            status = run_request(path, GATEWAY_ROUTES[path], user, rid, path)
            return JSONResponse({"status": status, "request_id": rid}, status_code=status)
        return endpoint
    for _p in GATEWAY_ROUTES:
        app.add_api_route(_p, _route(_p), methods=["GET"])
