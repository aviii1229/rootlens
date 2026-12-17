"""Demo system definition: services, ports and who calls whom.

This is the *ground truth* used to run the demo system. The analyzer does NOT
read it: it learns the topology from the architecture diagram PDF
(docs/architecture.pdf), like an on-call engineer would.
"""
import hmac
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "runtime" / "logs"
DB_PATH = ROOT / "runtime" / "rootlens.db"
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


def _strip_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1].strip()
    return s


def _strip_outer_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'") and s[0] not in s[1:-1]:
        return s[1:-1].strip()
    return s


def load_dotenv(path: Path | None = None) -> None:
    """Load key=value pairs from .env into os.environ without overriding existing vars."""
    env_path = Path(path) if path is not None else ROOT / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            continue
        os.environ.setdefault(key, _strip_quotes(val))


def parse_approvers(raw: str) -> list[tuple[str, str]]:
    """Parse RL_APPROVERS='name1:token1,name2:token2', rejecting ':' or ',' in names/tokens."""
    s = _strip_outer_quotes(raw)
    if not s:
        return []
    out: list[tuple[str, str]] = []
    for item in s.split(","):
        entry = item.strip()
        if not entry:
            raise ValueError("Invalid RL_APPROVERS entry: empty entry.")
        if entry.count(":") != 1:
            raise ValueError("Invalid RL_APPROVERS entry: names and tokens must use 'name:token' without extra ':' or ','.")
        raw_name, raw_token = entry.split(":", 1)
        name = _strip_quotes(raw_name)
        token = _strip_quotes(raw_token)
        if not name or not token:
            raise ValueError("Invalid RL_APPROVERS entry: name and token must be non-empty.")
        if ":" in name or "," in name or ":" in token or "," in token:
            raise ValueError("Invalid RL_APPROVERS entry: names and tokens must not contain ':' or ','.")
        out.append((name, token))
    return out


def get_approvers(env_path: Path | None = None) -> list[tuple[str, str]]:
    """Load .env (if present) and return parsed (name, token) approver pairs."""
    load_dotenv(env_path)
    return parse_approvers(os.environ.get("RL_APPROVERS", ""))


def verify_approver_token(token: str | None, approvers: list[tuple[str, str]]) -> str | None:
    """Return matching approver name using constant-time comparison, or None."""
    if not token:
        return None
    token_b = token.encode("utf-8")
    matched = None
    for name, expected in approvers:
        if hmac.compare_digest(token_b, expected.encode("utf-8")):
            matched = name
    return matched
