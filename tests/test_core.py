"""Fast unit tests: no services are started. Run:  python -m pytest -q"""
import json
import random
import socket
import sys
import threading
import time
from datetime import datetime

import pytest

from rootlens import config, docsgen, server
from rootlens.analyzer import knowledge
from rootlens.analyzer.engine import Engine
from rootlens.analyzer.knowledge import (
    load_architecture,
    load_runbooks,
    parse_architecture_image,
    parse_architecture_pdf,
    parse_runbook_image,
    parse_runbook_pdf,
)
from rootlens.analyzer.remediation import Executor, build_plan
from rootlens.analyzer.summary import DEFAULT_GEMINI_MODEL, get_summary_config, summarize_incident
from rootlens.config import SERVICES, get_approvers, get_start_timeout, load_dotenv, parse_approvers
from rootlens.storage import Storage
from rootlens.platform import orchestrator
from rootlens.platform.orchestrator import Orchestrator, PortInUseError, check_ports, is_port_busy


@pytest.fixture(scope="session")
def docs(tmp_path_factory):
    d = tmp_path_factory.mktemp("docs")
    docsgen.make_architecture(d / "architecture.pdf")
    docsgen.make_runbooks(d / "runbooks")
    return parse_architecture_pdf(d / "architecture.pdf"), load_runbooks(d / "runbooks")


def test_diagram_pdf_gives_exact_topology(docs):
    topo, _ = docs
    truth = sorted((a, b) for a, v in SERVICES.items() for b in v["deps"])
    assert topo.edges == truth
    assert topo.upstream_closure("ledger") == {"payments", "orders", "gateway"}


def test_runbooks_parsed(docs):
    _, ix = docs
    assert {r.action for r in ix.runbooks} >= {"rollback payments", "restart inventory", "restart auth"}


# ------------------------------------------------------------ synthetic logs
class Sim:
    """Feeds the engine synthetic logs with a fake clock (no processes)."""

    def __init__(self, topo):
        self.t = 1_000_000.0
        self.eng = Engine(topo, clock=lambda: self.t)
        self.fault = None
        self.rng = random.Random(1)
        for s, v in {"payments": "1.4.2"}.items():
            self.eng.add({"ts": self.t, "service": s, "version": v, "event": "start", "msg": "start"})

    def ev(self, svc, status=200, lat=10, **kw):
        self.eng.add({"ts": self.t, "service": svc, "status": status, "latency_ms": lat,
                      "user": f"u{self.rng.randint(1, 50)}", "endpoint": kw.pop("endpoint", "/x"),
                      "msg": kw.pop("msg", "ok"), "level": "ERROR" if status >= 500 else "INFO", **kw})

    def request(self):
        f, path = self.fault, self.rng.choice(["/checkout", "/browse"])
        chain = ["auth", "orders", "inventory", "payments", "ledger"] if path == "/checkout" else ["auth", "inventory"]
        if f == "auth_crash":
            self.ev("gateway", 502, 3, endpoint=path, kind="dependency_error", dependency="auth",
                    dep_error="connection_refused", msg="connect to auth failed")
            return
        for s in chain:
            if f == "ledger_slow" and s == "ledger":
                self.ev("ledger", 200, 1500)
                self.eng.add({"ts": self.t, "service": "ledger", "level": "WARN", "msg": "slow fsync took 1500 ms"})
                self.ev("payments", 504, 800, kind="dependency_error", dependency="ledger", dep_error="timeout")
                self.ev("orders", 502, 820, kind="dependency_error", dependency="payments", dep_error="upstream_5xx")
                self.ev("gateway", 502, 830, endpoint=path, kind="dependency_error", dependency="orders",
                        dep_error="upstream_5xx")
                return
            if f == "pay_bug" and s == "payments" and self.rng.random() < 0.65:
                self.ev("payments", 500, 5, kind="unhandled_exception", msg="KeyError: 'currency'")
                self.ev("orders", 502, 8, kind="dependency_error", dependency="payments", dep_error="upstream_5xx")
                self.ev("gateway", 502, 9, endpoint=path, kind="dependency_error", dependency="orders",
                        dep_error="upstream_5xx")
                return
            self.ev(s)
        self.ev("gateway", 200, 40, endpoint=path)

    def run(self, seconds, rps=15):
        for _ in range(int(seconds * 2)):
            for _ in range(rps // 2):
                self.request()
                self.t += 0.5 / (rps // 2)
            self.eng.tick()


@pytest.mark.parametrize("fault,root", [("ledger_slow", "ledger"), ("pay_bug", "payments"),
                                        ("auth_crash", "auth")])
def test_root_cause_not_loudest(docs, fault, root):
    topo, ix = docs
    sim = Sim(topo)
    sim.run(20)
    assert sim.eng.incident is None, "false alarm on healthy traffic"
    if fault == "pay_bug":
        sim.eng.add({"ts": sim.t, "service": "payments", "version": "2.0.0", "event": "start", "msg": "start"})
    sim.fault = fault
    sim.run(6)
    inc = sim.eng.incident
    assert inc is not None and inc.root == root
    assert inc.loudest["service"] != root          # gateway/orders are louder
    assert "gateway" in inc.blast["affected_services"]
    plan = build_plan(inc, ix, {"payments": "2.0.0"})
    expected = {"ledger_slow": "restart ledger", "pay_bug": "rollback payments --to 1.4.2",
                "auth_crash": "restart auth"}[fault]
    assert plan["command"].endswith(expected)


def test_no_fix_without_matching_approval(docs):
    topo, ix = docs
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)

    class FakeOrch:
        calls = []
        def restart(self, s): self.calls.append(("restart", s))
        def rollback(self, s, v): self.calls.append(("rollback", s, v))

    orch = FakeOrch()
    inc = sim.eng.incident
    inc.plan = build_plan(inc, ix, {})
    ex = Executor(orch, sim.eng)
    ok, _ = ex.approve("not-the-current-plan")
    assert not ok and orch.calls == []          # stale/unknown plan id is refused
    ok, _ = ex.reject(inc.plan["id"])
    assert orch.calls == []                     # rejecting runs nothing
    ok, _ = ex.approve(inc.plan["id"])
    assert ok
    import time
    time.sleep(0.2)
    assert orch.calls == [("restart", "ledger")]


def test_check_ports_detects_busy_socket():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert is_port_busy(port)
        with pytest.raises(PortInUseError) as exc_info:
            check_ports([port])
        msg = str(exc_info.value)
        assert str(port) in msg
        if sys.platform == "win32":
            assert "netstat" in msg and "taskkill" in msg
        else:
            assert "lsof" in msg

    assert not is_port_busy(port)
    check_ports([port])


def test_orchestrator_start_all_refuses_busy_port(monkeypatch, tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        busy_port = s.getsockname()[1]
        monkeypatch.setattr(orchestrator, "SERVICES", {"svc": {"port": busy_port, "deps": []}})
        orch = Orchestrator(tmp_path)
        with pytest.raises(PortInUseError) as exc_info:
            orch.start_all()
        assert str(busy_port) in str(exc_info.value)
        assert orch.procs == {}


def test_start_timeout_env_var(monkeypatch):
    monkeypatch.delenv("RL_START_TIMEOUT", raising=False)
    assert get_start_timeout() == (45.0 if sys.platform == "win32" else 20.0)
    monkeypatch.setenv("RL_START_TIMEOUT", "12.5")
    assert get_start_timeout() == 12.5
    monkeypatch.setenv("RL_START_TIMEOUT", "0")
    with pytest.raises(ValueError):
        get_start_timeout()


def test_concurrent_snapshot_and_approve(docs):
    topo, ix = docs
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)

    class SlowOrch:
        def __init__(self):
            self.calls = []

        def restart(self, s):
            time.sleep(0.05)
            self.calls.append(("restart", s))

        def rollback(self, s, v):
            self.calls.append(("rollback", s, v))

    orch = SlowOrch()
    with sim.eng.lock:
        inc = sim.eng.incident
        inc.plan = build_plan(inc, ix, {})
    plan_id = inc.plan["id"]
    ex = Executor(orch, sim.eng)

    errors = []
    approved = []
    stop = threading.Event()

    def snap_worker():
        try:
            while not stop.is_set():
                snap = sim.eng.snapshot()
                json.dumps(snap)
        except Exception as e:
            errors.append(e)

    def plan_worker():
        try:
            while not stop.is_set():
                with sim.eng.lock:
                    cur = sim.eng.incident
                    if cur is not None and cur.status == "open":
                        cur.plan = build_plan(cur, ix, {})
                time.sleep(0.001)
        except Exception as e:
            errors.append(e)

    def approve_worker():
        try:
            ok, _ = ex.approve(plan_id)
            approved.append(ok)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=snap_worker) for _ in range(4)]
    threads += [threading.Thread(target=plan_worker)]
    threads += [threading.Thread(target=approve_worker) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.15)
    stop.set()
    for t in threads:
        t.join(timeout=2)

    assert errors == []
    assert approved.count(True) == 1
    assert orch.calls == [("restart", "ledger")]


def test_deploy_evidence_wording(docs):
    topo, _ = docs
    sim = Sim(topo)
    sim.run(20)
    deploy_ts = sim.t
    sim.eng.add({"ts": deploy_ts, "service": "payments", "version": "2.0.0", "event": "start", "msg": "start"})
    sim.fault = "pay_bug"
    sim.run(6)
    when = datetime.fromtimestamp(deploy_ts).strftime("%H:%M:%S")
    assert sim.eng.incident.evidence[0] == (
        f"payments was deployed 1.4.2 -> 2.0.0 at {when}; errors began immediately after"
    )

    sim2 = Sim(topo)
    sim2.run(20)
    deploy_ts2 = sim2.t
    sim2.eng.add({"ts": deploy_ts2, "service": "payments", "version": "2.0.0", "event": "start", "msg": "start"})
    sim2.run(2.5)
    sim2.fault = "pay_bug"
    sim2.run(6)
    assert "before the first error" in sim2.eng.incident.evidence[0]
    assert "errors began immediately after" not in sim2.eng.incident.evidence[0]


@pytest.fixture(scope="session")
def image_docs(tmp_path_factory):
    d = tmp_path_factory.mktemp("img_docs")
    docsgen.make_architecture(d / "architecture.pdf")
    docsgen.make_runbooks(d / "runbooks")
    docsgen.make_images(d, runbook_id="RB-101")
    return d


def test_png_diagram_matches_pdf_edges(image_docs):
    pdf_topo = parse_architecture_pdf(image_docs / "architecture.pdf")
    img_topo = parse_architecture_image(image_docs / "architecture.png")
    assert img_topo.services == pdf_topo.services
    assert img_topo.edges == pdf_topo.edges
    assert len(img_topo.edges) == 6
    assert img_topo.method == "image OCR"
    assert img_topo.warnings == []


def test_png_runbook_matches_pdf_action(image_docs):
    rb_pdf = parse_runbook_pdf(image_docs / "runbooks" / "RB-101.pdf")
    rb_img = parse_runbook_image(image_docs / "runbooks" / "RB-101.png")
    assert rb_img.id == rb_pdf.id
    assert rb_img.service == rb_pdf.service
    assert rb_img.action == rb_pdf.action == "rollback payments"
    assert rb_pdf.source_type == "pdf"
    assert rb_img.source_type == "image"
    assert rb_img.warnings == []

    ix = load_runbooks(image_docs / "runbooks", prefer="image")
    rb101 = next(r for r in ix.runbooks if r.id == "RB-101")
    assert rb101.source_type == "image"
    assert rb101.action == "rollback payments"


def test_image_diagram_warns_on_missing_edge(image_docs, tmp_path):
    import cv2

    img = cv2.imread(str(image_docs / "architecture.png"))
    # Erase the payments -> ledger arrow in the bottom-center region
    cv2.rectangle(img, (1100, 1060), (1230, 1235), (255, 255, 255), -1)
    broken = tmp_path / "broken_arch.png"
    cv2.imwrite(str(broken), img)
    topo = parse_architecture_image(broken)
    assert len(topo.edges) < 6
    assert topo.warnings
    assert any("Isolated" in w or "Fewer" in w for w in topo.warnings)


def test_parse_approvers_validation(tmp_path, monkeypatch):
    assert parse_approvers(' "alice" : "tok1" , \'bob\':\'tok2\' ') == [("alice", "tok1"), ("bob", "tok2")]
    assert parse_approvers("") == []
    for bad in ("alice:tok:extra", "alice,bob:tok", "alice:tok,", ":tok", "alice:"):
        with pytest.raises(ValueError):
            parse_approvers(bad)

    env_file = tmp_path / ".env"
    env_file.write_text('# comment\nRL_APPROVERS="avira:t1,judge:t2"\n', encoding="utf-8")
    monkeypatch.delenv("RL_APPROVERS", raising=False)
    load_dotenv(env_file)
    assert get_approvers(env_file) == [("avira", "t1"), ("judge", "t2")]


def test_approval_auth_endpoints(docs, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "ROOT", tmp_path)
    topo, ix = docs
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)

    class FakeOrch:
        def __init__(self):
            self.calls = []
        def restart(self, s): self.calls.append(("restart", s))
        def rollback(self, s, v): self.calls.append(("rollback", s, v))

    orch = FakeOrch()
    with sim.eng.lock:
        inc = sim.eng.incident
        inc.plan = build_plan(inc, ix, {})
    plan_id = inc.plan["id"]
    ex = Executor(orch, sim.eng)

    class FakeRuntime:
        def __init__(self):
            self.engine = sim.eng
            self.executor = ex

        def state(self):
            with self.engine.lock:
                snap = self.engine.snapshot()
                audit = list(self.executor.audit[-20:])
            return {**snap, "audit": audit, "approval_protected": bool(get_approvers())}

    monkeypatch.setattr(server, "rt", FakeRuntime())
    monkeypatch.setenv("RL_APPROVERS", "avira:tok-alpha,judge:tok-beta")

    client = TestClient(server.app)
    assert client.post(f"/api/plan/{plan_id}/approve").status_code == 401
    assert client.post(f"/api/plan/{plan_id}/approve", headers={"X-Approver-Token": "wrong"}).status_code == 401
    assert client.post(f"/api/plan/{plan_id}/reject").status_code == 401
    assert client.post(f"/api/plan/{plan_id}/reject", headers={"X-Approver-Token": "wrong"}).status_code == 401
    assert orch.calls == []

    # Stale plan id still refused with 409 when token is valid
    stale = client.post("/api/plan/stale-id/approve", headers={"X-Approver-Token": "tok-alpha"})
    assert stale.status_code == 409

    ok = client.post(f"/api/plan/{plan_id}/approve", headers={"X-Approver-Token": "tok-alpha"})
    assert ok.status_code == 200
    time.sleep(0.15)
    assert orch.calls == [("restart", "ledger")]
    assert ex.audit[-1]["by"] == "avira"

    rep = client.get("/api/report").text
    assert "by avira" in rep
    assert "tok-alpha" not in rep and "tok-beta" not in rep
    assert "tok-alpha" not in json.dumps(client.get("/api/state").json())

    # Unprotected fallback when RL_APPROVERS is unset
    monkeypatch.delenv("RL_APPROVERS", raising=False)
    st = client.get("/api/state").json()
    assert st["approval_protected"] is False
    rej = client.post(f"/api/plan/{plan_id}/reject")
    assert rej.status_code == 200
    assert ex.audit[-1]["by"] == "on-call engineer"


def test_missing_tesseract_does_not_crash_pdf_and_warns_on_image(image_docs, monkeypatch):
    import pytesseract

    def _fail(*_a, **_kw):
        raise pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(pytesseract, "image_to_data", _fail)
    monkeypatch.setenv("RL_DOCS_SOURCE", "auto")

    # Default PDF mode must still parse and diagnose cleanly without Tesseract
    topo = load_architecture(image_docs)
    ix = load_runbooks(image_docs / "runbooks")
    assert len(topo.edges) == 6
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)
    assert sim.eng.incident is not None and sim.eng.incident.root == "ledger"
    assert build_plan(sim.eng.incident, ix, {})["command"].endswith("restart ledger")

    # Image OCR fails gracefully with a warning instead of crashing
    bad_topo = parse_architecture_image(image_docs / "architecture.png")
    assert bad_topo.warnings and "Tesseract OCR binary not found" in bad_topo.warnings[0]
    bad_rb = parse_runbook_image(image_docs / "runbooks" / "RB-101.png")
    assert bad_rb.warnings and "Tesseract OCR binary not found" in bad_rb.warnings[0]


def test_storage_persists_across_reopen_and_clears(tmp_path):
    db = tmp_path / "rootlens.db"
    st = Storage(db)
    st.save_incident({"id": "i1", "root": "inventory", "status": "resolved", "timeline": []}, run_started_at=1000.0)
    st.save_incident({"id": "i2", "root": "auth", "status": "resolved", "timeline": []}, run_started_at=2000.0)
    st.save_audit({"ts": 1005.0, "incident": "i1", "plan": "p1", "decision": "approved", "by": "avira",
                   "command": "rootlens-ctl restart inventory"}, run_started_at=1000.0)
    st.save_audit({"ts": 2005.0, "incident": "i2", "plan": "p2", "decision": "rejected", "by": "judge"},
                  run_started_at=2000.0)
    st.close()

    st2 = Storage(db)
    incs = st2.load_incidents(10)
    auds = st2.load_audit(10)
    assert [i["id"] for i in incs] == ["i1", "i2"]
    assert [i["run_started_at"] for i in incs] == [1000.0, 2000.0]
    assert [a["by"] for a in auds] == ["avira", "judge"]

    st2.clear()
    assert st2.load_incidents(10) == []
    assert st2.load_audit(10) == []
    st2.close()


def test_clear_history_endpoint_auth(docs, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "ROOT", tmp_path)
    db = tmp_path / "hist.db"
    st = Storage(db)
    st.save_incident({"id": "old1", "root": "ledger", "status": "resolved", "evidence": [], "blast": {
        "affected_services": [], "users_affected": 0, "failed_requests": 0}, "timeline": []}, run_started_at=1500.0)
    st.save_audit({"ts": 1501.0, "incident": "old1", "plan": "p1", "decision": "approved", "by": "avira",
                   "command": "rootlens-ctl restart ledger"}, run_started_at=1500.0)
    st.flush()

    topo, _ = docs
    eng = Engine(topo)

    class FakeRuntime:
        def __init__(self):
            self.engine = eng
            self.storage = st

        def clear_history(self):
            self.storage.clear()

        def state(self):
            return {
                "health": {},
                "incident": None,
                "resolved": self.storage.load_incidents(50),
                "audit": self.storage.load_audit(50),
                "approval_protected": bool(get_approvers()),
            }

    monkeypatch.setattr(server, "rt", FakeRuntime())
    monkeypatch.setenv("RL_APPROVERS", "avira:tok-alpha,judge:tok-beta")

    client = TestClient(server.app)
    assert client.post("/api/history/clear").status_code == 401
    assert client.post("/api/history/clear", headers={"X-Approver-Token": "wrong"}).status_code == 401
    assert len(st.load_incidents(10)) == 1
    assert len(st.load_audit(10)) == 1

    rep_before = client.get("/api/report").text
    assert "ledger" in rep_before and "by avira" in rep_before and "tok-alpha" not in rep_before

    ok = client.post("/api/history/clear", headers={"X-Approver-Token": "tok-alpha"})
    assert ok.status_code == 200
    assert st.load_incidents(10) == []
    assert st.load_audit(10) == []
    cur = client.get("/api/state").json()
    assert cur["resolved"] == [] and cur["audit"] == []
    st.close()


def _sample_inc():
    return {
        "id": "abc123",
        "root": "inventory",
        "evidence": ["inventory: 100% of its requests fail with pool exhausted"],
        "blast": {"affected_services": ["gateway", "orders"], "users_affected": 42, "users_active": 50,
                  "failed_requests": 80},
        "plan": {"command": "rootlens-ctl restart inventory", "runbook_title": "Inventory DB pool"},
    }


def test_summary_disabled_when_no_key(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("RL_AI_DISABLED", raising=False)
    assert get_summary_config() is None
    assert summarize_incident(_sample_inc()) == (None, None)

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("RL_AI_DISABLED", "1")
    assert get_summary_config() is None
    assert summarize_incident(_sample_inc()) == (None, None)


def test_summary_success_and_prompt_sanitization(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("RL_AI_DISABLED", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-secret-key")
    monkeypatch.delenv("RL_LLM_MODEL", raising=False)

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["header_key"] = request.headers.get("x-goog-api-key")
        seen["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "Inventory DB pool exhaustion is breaking checkout."}]}}]
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        text, model = summarize_incident(_sample_inc(), client=client)

    assert text == "Inventory DB pool exhaustion is breaking checkout."
    assert model == DEFAULT_GEMINI_MODEL
    assert seen["header_key"] == "fake-secret-key"
    assert "fake-secret-key" not in seen["url"]
    assert "fake-secret-key" not in seen["body"]
    assert "inventory" in seen["body"] and "rootlens-ctl restart inventory" in seen["body"]


def test_summary_timeout_and_invalid_response(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("RL_AI_DISABLED", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-secret-key")

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(timeout_handler)) as client:
        assert summarize_incident(_sample_inc(), client=client) == (None, None)

    def error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    with httpx.Client(transport=httpx.MockTransport(error_handler)) as client:
        assert summarize_incident(_sample_inc(), client=client) == (None, None)

    def bad_json_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"candidates": []})

    with httpx.Client(transport=httpx.MockTransport(bad_json_handler)) as client:
        assert summarize_incident(_sample_inc(), client=client) == (None, None)


def test_summary_timeout_then_success_on_retry(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("RL_AI_DISABLED", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-secret-key")
    monkeypatch.setenv("RL_LLM_TIMEOUT", "7.5")

    attempts = []

    def retry_handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.extensions.get("timeout"))
        if len(attempts) == 1:
            raise httpx.TimeoutException("first attempt timed out", request=request)
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "Recovered on retry."}]}}]
        })

    with httpx.Client(transport=httpx.MockTransport(retry_handler)) as client:
        text, model = summarize_incident(_sample_inc(), client=client)

    assert len(attempts) == 2
    assert text == "Recovered on retry."
    assert model == DEFAULT_GEMINI_MODEL


def test_summary_runs_once_and_persists_in_history(docs, tmp_path, monkeypatch):
    from rootlens.analyzer.engine import _inc
    from rootlens.runtime import Runtime

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("RL_AI_DISABLED", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("RL_LLM_MODEL", "gemini-3.5-flash-lite")

    calls = []

    def fake_summarize(inc_snap):
        calls.append(inc_snap["id"])
        return "Summary text for incident.", "gemini-3.5-flash-lite"

    monkeypatch.setattr("rootlens.runtime.summarize_incident", fake_summarize)

    topo, ix = docs
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)
    with sim.eng.lock:
        inc = sim.eng.incident
        inc.plan = build_plan(inc, ix, {})

    rt = object.__new__(Runtime)
    rt.engine = sim.eng
    rt.storage = Storage(tmp_path / "sum.db")
    rt.run_started_at = 1234.0
    rt.chaos_events = lambda: []
    rt._summary_started = set()

    # Simulate already-resolved incident updated by _generate_summary
    with sim.eng.lock:
        inc.status = "resolved"
        inc.recovered_at = sim.t
        snap = _inc(inc)
    rt.storage.save_incident(snap, 1234.0)

    rt._generate_summary(inc, snap)
    rt.storage.flush()
    loaded = rt.storage.load_incidents(10)
    assert len(calls) == 1
    assert inc.ai_status == "ready"
    assert inc.ai_summary == "Summary text for incident."
    assert inc.root == "ledger"
    assert loaded[0]["ai_summary"] == "Summary text for incident."
    assert loaded[0]["ai_model"] == "gemini-3.5-flash-lite"
    rt.storage.close()


def test_clock_jump_pause_relearns_without_incident(docs):
    topo, _ = docs
    sim = Sim(topo)
    sim.run(20)
    assert sim.eng.incident is None

    # Jump fake clock by 3600s and tick once before traffic, then resume healthy traffic
    sim.t += 3600.0
    sim.eng.tick()
    assert sim.eng.snapshot()["resuming"] is True
    assert sim.eng.incident is None

    sim.run(5)
    assert sim.eng.snapshot()["resuming"] is True
    assert sim.eng.incident is None

    sim.run(10)
    assert sim.eng.snapshot()["resuming"] is False
    assert sim.eng.incident is None


def test_open_incident_self_resolves_after_20s(docs):
    topo, _ = docs
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)
    assert sim.eng.incident is not None and sim.eng.incident.root == "ledger"

    # Fault clears on its own without any approval (4s window clears, then 20s healthy)
    sim.fault = None
    sim.run(15)
    assert sim.eng.incident is not None  # < 20s healthy so far

    sim.run(11)
    assert sim.eng.incident is None
    assert len(sim.eng.resolved) == 1
    res = sim.eng.resolved[0]
    assert res.status == "cleared without action"
    assert res.plan is None
    assert any("Cleared without action" in msg for _, msg in res.timeline)


def test_dismiss_requires_token_and_audits(docs, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("RL_APPROVERS", "avira:tok-a,judge:tok-j")
    topo, ix = docs
    sim = Sim(topo)
    sim.run(20)
    sim.fault = "ledger_slow"
    sim.run(6)

    class FakeOrch:
        calls = []
        def restart(self, s): self.calls.append(("restart", s))
        def rollback(self, s, v): self.calls.append(("rollback", s, v))

    with sim.eng.lock:
        sim.eng.incident.plan = build_plan(sim.eng.incident, ix, {})
    ex = Executor(FakeOrch(), sim.eng)

    class FakeRuntime:
        def __init__(self):
            self.engine = sim.eng
            self.executor = ex

        def state(self):
            with self.engine.lock:
                snap = self.engine.snapshot()
                audit = list(self.executor.audit[-20:])
            return {**snap, "audit": audit, "approval_protected": bool(get_approvers())}

    monkeypatch.setattr(server, "rt", FakeRuntime())
    client = TestClient(server.app)

    assert client.post("/api/incident/dismiss").status_code == 401
    assert client.post("/api/incident/dismiss", headers={"X-Approver-Token": "wrong"}).status_code == 401
    assert sim.eng.incident is not None

    ok = client.post("/api/incident/dismiss", headers={"X-Approver-Token": "tok-a"})
    assert ok.status_code == 200
    assert sim.eng.incident is None
    assert len(sim.eng.resolved) == 1
    assert sim.eng.resolved[0].status == "dismissed"
    assert sim.eng.resolved[0].plan is None
    assert ex.audit[-1]["decision"] == "dismissed" and ex.audit[-1]["by"] == "avira"
    rep = client.get("/api/report").text
    assert "dismissed" in rep and "by avira" in rep
    assert FakeOrch.calls == []


def test_chaos_event_older_than_60s_not_linked():
    from rootlens.runtime import Runtime

    rt = object.__new__(Runtime)
    rt.run_started_at = 1000.0
    old_chaos = [{"ts": 1000.0, "scenario": "inventory-db-pool", "expected_root": "inventory"}]

    stale_inc = {"onset": 1100.0, "diagnosed_at": 1103.0, "root": "orders"}
    rt._enrich_incident(stale_inc, old_chaos)
    assert "injected" not in stale_inc
    assert "time_to_diagnosis_s" not in stale_inc

    fresh_inc = {"onset": 1050.0, "diagnosed_at": 1052.5, "root": "inventory"}
    rt._enrich_incident(fresh_inc, old_chaos)
    assert fresh_inc["injected"]["scenario"] == "inventory-db-pool"
    assert fresh_inc["time_to_diagnosis_s"] == 52.5


def test_symptom_guard_blocks_empty_incident(docs):
    from rootlens.analyzer.engine import Health

    topo, _ = docs
    eng = Engine(topo, clock=lambda: 1000.0)
    h = Health(service="orders", anomalies=["silent"], state="anomalous", silent_for=10.0)
    assert not eng._has_concrete_symptom("orders", h, {}, 1000.0)
    # 1 random timeout is still blocked; >=2 caller reach failures is allowed
    blame1 = {("gateway", "orders"): {"count": 1, "kinds": {"timeout": 1}}}
    assert not eng._has_concrete_symptom("orders", h, blame1, 1000.0)
    blame2 = {("gateway", "orders"): {"count": 2, "kinds": {"connection_refused": 2}}}
    assert eng._has_concrete_symptom("orders", h, blame2, 1000.0)
