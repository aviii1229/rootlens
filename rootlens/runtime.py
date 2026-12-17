"""Wires everything together: demo system + analyzer.

The analyzer side (ingestor, engine, runbooks, topology) only sees log files and
PDFs. The orchestrator is used only to execute an approved fix and to break
things in the demo.
"""
import atexit
import json
import shutil
import threading
import time
import weakref

from pathlib import Path

from rootlens.analyzer.engine import Engine, _inc
from rootlens.analyzer.ingest import LogIngestor
from rootlens.analyzer.knowledge import IMAGE_EXTS, load_architecture, load_runbooks
from rootlens.analyzer.remediation import Executor, build_plan
from rootlens.analyzer.summary import get_summary_config, summarize_incident
from rootlens.config import CHAOS_LOG, DB_PATH, DOCS_DIR, LOG_DIR, get_approvers
from rootlens.platform.loadgen import LoadGenerator
from rootlens.platform.orchestrator import Orchestrator
from rootlens.platform.scenarios import SCENARIOS, inject
from rootlens.storage import Storage


class Runtime:
    def __init__(self, rps: float = 15.0, db_path: Path | None = None):
        has_arch = (DOCS_DIR / "architecture.pdf").exists() or any(
            (DOCS_DIR / f"architecture{ext}").exists() for ext in IMAGE_EXTS
        )
        if not has_arch:
            from rootlens import docsgen
            docsgen.main([])
        self.topology = load_architecture(DOCS_DIR)
        self.runbooks = load_runbooks(DOCS_DIR / "runbooks")
        self.engine = Engine(self.topology)
        self.orch = Orchestrator(LOG_DIR)
        self.storage = Storage(db_path if db_path is not None else DB_PATH)
        self.run_started_at = time.time()
        self._prior_resolved = self.storage.load_incidents(50)
        self._prior_audit = self.storage.load_audit(50)
        self._saved_resolved_count = 0
        self._summary_started: set[str] = set()
        self.executor = Executor(self.orch, self.engine, on_audit=self._on_audit)
        self.ingestor = LogIngestor(LOG_DIR, self.engine.add)
        self.loadgen = LoadGenerator(rps=rps)
        self.started_at = None
        self._stop = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopped = False
        ref = weakref.ref(self)
        atexit.register(lambda r=ref: (rt := r()) is not None and rt.stop())

    def _on_audit(self, rec: dict):
        rec["run_started_at"] = self.run_started_at
        self.storage.save_audit(rec, self.run_started_at)

    def _enrich_incident(self, inc: dict, chaos: list[dict]):
        inc.setdefault("run_started_at", self.run_started_at)
        before = [
            c for c in chaos
            if c["ts"] <= inc["diagnosed_at"] and inc["onset"] - c["ts"] <= 60.0
        ]
        if before:
            c = before[-1]
            inc["injected"] = c
            inc["time_to_diagnosis_s"] = round(inc["diagnosed_at"] - c["ts"], 2)
            inc["correct"] = c["expected_root"] == inc["root"]
        if inc.get("recovered_at") and inc.get("fix_started_at"):
            inc["time_to_recovery_s"] = round(inc["recovered_at"] - inc["fix_started_at"], 2)

    def start(self):
        shutil.rmtree(LOG_DIR, ignore_errors=True)
        CHAOS_LOG.unlink(missing_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.run_started_at = time.time()
        self._prior_resolved = self.storage.load_incidents(50)
        self._prior_audit = self.storage.load_audit(50)
        self._saved_resolved_count = 0
        self._summary_started.clear()
        self.orch.start_all()
        self.ingestor.start()
        self.loadgen.start()
        self.started_at = self.run_started_at
        threading.Thread(target=self._loop, daemon=True, name="engine").start()

    def _generate_summary(self, inc, inc_snap: dict):
        text, model = summarize_incident(inc_snap)
        resolved_payload = None
        with self.engine.lock:
            if text:
                inc.ai_summary = text
                inc.ai_model = model
                inc.ai_status = "ready"
            else:
                inc.ai_summary = None
                inc.ai_status = "failed"
            if inc.status == "resolved":
                resolved_payload = _inc(inc)
        if resolved_payload is not None:
            self._enrich_incident(resolved_payload, self.chaos_events())
            self.storage.update_incident(resolved_payload, self.run_started_at)

    def _loop(self):
        while not self._stop.is_set():
            t = time.perf_counter()
            newly_resolved = []
            pending_summary = None
            with self.engine.lock:
                self.engine.tick()
                inc = self.engine.incident
                if inc is not None and inc.status == "open":
                    inc.plan = build_plan(inc, self.runbooks, self.orch.versions)
                if inc is not None and inc.plan is not None and inc.id not in self._summary_started:
                    self._summary_started.add(inc.id)
                    cfg = get_summary_config()
                    if cfg is not None:
                        inc.ai_status = "loading"
                        inc.ai_model = cfg[1]
                        pending_summary = (inc, _inc(inc))
                while self._saved_resolved_count < len(self.engine.resolved):
                    newly_resolved.append(_inc(self.engine.resolved[self._saved_resolved_count]))
                    self._saved_resolved_count += 1
            if pending_summary is not None:
                threading.Thread(target=self._generate_summary, args=pending_summary,
                                 daemon=True, name="ai-summary").start()
            if newly_resolved:
                chaos = self.chaos_events()
                for item in newly_resolved:
                    self._enrich_incident(item, chaos)
                    self.storage.save_incident(item, self.run_started_at)
            time.sleep(max(0.0, 0.5 - (time.perf_counter() - t)))

    def stop(self):
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop.set()
        self.loadgen.stop()
        self.ingestor.stop()
        self.orch.stop_all()
        self.storage.close()

    def clear_history(self):
        self.storage.clear()
        with self.engine.lock:
            self._prior_resolved = []
            self._prior_audit = []
            self.engine.resolved.clear()
            self.executor.audit.clear()
            self._saved_resolved_count = 0

    def break_system(self, scenario: str):
        if scenario not in SCENARIOS:
            raise KeyError(scenario)
        threading.Thread(target=inject, args=(self.orch, scenario), daemon=True).start()

    def chaos_events(self):
        if not CHAOS_LOG.exists():
            return []
        return [json.loads(l) for l in CHAOS_LOG.read_text(encoding="utf-8").splitlines() if l.strip()]

    def state(self):
        with self.engine.lock:
            snap = self.engine.snapshot()
            current_audit = [dict(a, run_started_at=a.get("run_started_at", self.run_started_at))
                             for a in self.executor.audit[-20:]]
            prior_resolved = [dict(i) for i in self._prior_resolved]
            prior_audit = [dict(a) for a in self._prior_audit]
        chaos = self.chaos_events()
        for inc in [snap["incident"], *snap["resolved"]]:
            if not inc:
                continue
            self._enrich_incident(inc, chaos)
        snap["resolved"] = (prior_resolved + snap["resolved"])[-50:]
        snap.update({
            "now": time.time(),
            "run_started_at": self.run_started_at,
            "uptime": round(time.time() - self.started_at, 1) if self.started_at else 0,
            "warming_up": bool(self.started_at and time.time() - self.started_at < 15),
            "topology": {"services": self.topology.services, "edges": self.topology.edges,
                         "source": self.topology.source, "file": Path(self.topology.source).name,
                         "method": self.topology.method, "warnings": list(self.topology.warnings)},
            "runbooks": [{"id": r.id, "title": r.title, "service": r.service, "action": r.action,
                          "source_type": r.source_type, "file": Path(r.path).name,
                          "warnings": list(r.warnings)}
                         for r in self.runbooks.runbooks],
            "knowledge_warnings": list(self.topology.warnings) + [
                w for r in self.runbooks.runbooks for w in r.warnings
            ],
            "services": self.orch.status(),
            "streams": self.ingestor.streams, "lines_ingested": self.ingestor.lines,
            "scenarios": {k: {"title": v["title"], "description": v["description"]}
                          for k, v in SCENARIOS.items()},
            "audit": (prior_audit + current_audit)[-50:],
            "approval_protected": bool(get_approvers()),
        })
        return snap
