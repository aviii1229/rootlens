"""Demo system definition: services, ports and who calls whom.

This is the *ground truth* used to run the demo system. The analyzer does NOT
read it: it learns the topology from the architecture diagram PDF
(docs/architecture.pdf), like an on-call engineer would.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "runtime" / "logs"
CHAOS_LOG = ROOT / "runtime" / "chaos_events.jsonl"   # demo-only; analyzer never reads it
DOCS_DIR = ROOT / "docs"

STABLE_VERSIONS = {
    "gateway": "3.2.0",
    "auth": "1.9.4",
    "orders": "2.6.1",
    "inventory": "1.12.0",
    "payments": "1.4.2",
    "ledger": "0.9.8",
}

SERVICES = {
    #  name        port   downstream dependencies
    "gateway":   {"port": 8101, "deps": ["auth", "orders", "inventory"]},
    "auth":      {"port": 8102, "deps": []},
    "orders":    {"port": 8103, "deps": ["inventory", "payments"]},
    "inventory": {"port": 8104, "deps": []},
    "payments":  {"port": 8105, "deps": ["ledger"]},
    "ledger":    {"port": 8106, "deps": []},
}

# Which dependencies the gateway calls for each public endpoint.
GATEWAY_ROUTES = {
    "/checkout": ["auth", "orders"],
    "/browse": ["auth", "inventory"],
}

# Per-caller timeouts (seconds) when calling a dependency.
CALL_TIMEOUTS = {("payments", "ledger"): 0.8}
DEFAULT_TIMEOUT = 2.5

DASHBOARD_PORT = 8000


def get_start_timeout() -> float:
    """Return service health-check timeout from RL_START_TIMEOUT (45s on Windows, 20s elsewhere)."""
    raw = os.environ.get("RL_START_TIMEOUT", "").strip()
    if raw:
        val = float(raw)
        if val <= 0:
            raise ValueError(f"RL_START_TIMEOUT must be > 0, got {raw!r}")
        return val
    return 45.0 if sys.platform == "win32" else 20.0
