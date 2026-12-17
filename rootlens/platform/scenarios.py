"""Ways to break the demo system on purpose.

Each injection is recorded in runtime/chaos_events.jsonl ONLY so the dashboard can
report "time from failure to diagnosis". The analyzer never reads this file.
"""
import json
import time

import httpx

from rootlens.config import CHAOS_LOG, SERVICES


def _chaos(svc: str, mode: str):
    httpx.post(f"http://127.0.0.1:{SERVICES[svc]['port']}/admin/chaos",
               params={"mode": mode}, timeout=2)


SCENARIOS = {
    "payments-bad-deploy": {
        "title": "Bad deploy: payments v2.0.0",
        "description": "A new payments release crashes on most charges (KeyError). "
                       "Gateway and orders get loud; payments is the root cause.",
        "expected_root": "payments",
        "run": lambda orch: orch.deploy("payments", "2.0.0"),
    },
    "inventory-db-pool": {
        "title": "Inventory DB connection pool exhausted",
        "description": "Inventory cannot get DB connections; browse and checkout both fail.",
        "expected_root": "inventory",
        "run": lambda orch: _chaos("inventory", "db_pool_exhausted"),
    },
    "ledger-slow-disk": {
        "title": "Ledger slow disk (no errors in ledger itself)",
        "description": "Ledger only gets slow; payments times out, orders and gateway fail. "
                       "The root service logs no errors at all.",
        "expected_root": "ledger",
        "run": lambda orch: _chaos("ledger", "slow_disk"),
    },
    "auth-crash": {
        "title": "Auth process crash",
        "description": "Auth is killed with no shutdown log; it simply goes silent.",
        "expected_root": "auth",
        "run": lambda orch: orch.kill("auth"),
    },
}


def inject(orch, name: str) -> float:
    sc = SCENARIOS[name]
    t = time.time()
    CHAOS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(CHAOS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": t, "scenario": name, "expected_root": sc["expected_root"]}) + "\n")
    sc["run"](orch)
    return t
