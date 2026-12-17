"""Lightweight SQLite persistence for resolved incidents and approval audit records."""
import contextlib
import json
import queue
import sqlite3
import threading
from pathlib import Path

from rootlens.config import DB_PATH


class Storage:
    """Thread-safe SQLite repository with non-blocking queued writes."""

    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._queue: queue.Queue = queue.Queue()
        self._read_lock = threading.Lock()
        self._closed = False
        self._init_schema()
        self._worker = threading.Thread(target=self._run, daemon=True, name="storage-writer")
        self._worker.start()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL,
                    run_started_at REAL NOT NULL,
                    resolved_at REAL NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    run_started_at REAL NOT NULL,
                    incident_id TEXT,
                    plan_id TEXT,
                    decision TEXT NOT NULL,
                    by TEXT NOT NULL,
                    command TEXT,
                    payload TEXT NOT NULL
                )
                """
            )

    def _run(self) -> None:
        conn = self._connect()
        try:
            while True:
                item = self._queue.get()
                op = item[0]
                if op == "stop":
                    item[1].set()
                    break
                if op == "flush":
                    item[1].set()
                    continue
                if op == "incident":
                    _, inc, run_started_at = item
                    payload = json.dumps(inc, default=str)
                    with conn:
                        conn.execute(
                            "INSERT INTO incidents (id, run_started_at, resolved_at, payload) VALUES (?, ?, ?, ?)",
                            (
                                str(inc.get("id", "")),
                                float(run_started_at),
                                float(inc.get("recovered_at") or inc.get("diagnosed_at") or run_started_at),
                                payload,
                            ),
                        )
                elif op == "audit":
                    _, rec, run_started_at = item
                    payload = json.dumps(rec, default=str)
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO audit (ts, run_started_at, incident_id, plan_id, decision, by, command, payload)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                float(rec.get("ts") or run_started_at),
                                float(run_started_at),
                                rec.get("incident"),
                                rec.get("plan"),
                                str(rec.get("decision", "")),
                                str(rec.get("by", "")),
                                rec.get("command"),
                                payload,
                            ),
                        )
                elif op == "clear":
                    with conn:
                        conn.execute("DELETE FROM incidents")
                        conn.execute("DELETE FROM audit")
                    item[1].set()
                elif op == "update_incident":
                    _, inc, run_started_at = item
                    payload = json.dumps(inc, default=str)
                    with conn:
                        conn.execute(
                            "UPDATE incidents SET payload = ? WHERE id = ? AND run_started_at = ?",
                            (payload, str(inc.get("id", "")), float(run_started_at)),
                        )
        finally:
            conn.close()

    def save_incident(self, inc: dict, run_started_at: float) -> None:
        if not self._closed:
            self._queue.put(("incident", dict(inc), float(run_started_at)))

    def update_incident(self, inc: dict, run_started_at: float) -> None:
        if not self._closed:
            self._queue.put(("update_incident", dict(inc), float(run_started_at)))

    def save_audit(self, rec: dict, run_started_at: float) -> None:
        if not self._closed:
            self._queue.put(("audit", dict(rec), float(run_started_at)))

    def flush(self, timeout: float = 5.0) -> None:
        if self._closed or not self._worker.is_alive():
            return
        ev = threading.Event()
        self._queue.put(("flush", ev))
        ev.wait(timeout=timeout)

    def clear(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        ev = threading.Event()
        self._queue.put(("clear", ev))
        ev.wait(timeout=timeout)

    def load_incidents(self, limit: int = 50) -> list[dict]:
        self.flush()
        with self._read_lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT payload, run_started_at FROM incidents ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for payload, run_ts in reversed(rows):
            rec = json.loads(payload)
            rec.setdefault("run_started_at", run_ts)
            out.append(rec)
        return out

    def load_audit(self, limit: int = 50) -> list[dict]:
        self.flush()
        with self._read_lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT payload, run_started_at FROM audit ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for payload, run_ts in reversed(rows):
            rec = json.loads(payload)
            rec.setdefault("run_started_at", run_ts)
            out.append(rec)
        return out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._worker.is_alive():
            ev = threading.Event()
            self._queue.put(("stop", ev))
            ev.wait(timeout=5.0)
            self._worker.join(timeout=5.0)
