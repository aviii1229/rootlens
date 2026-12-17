"""Optional plain-English incident summary via Gemini REST API (disabled by default)."""
import os

import httpx

from rootlens.config import load_dotenv

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_LLM_TIMEOUT = 12.0
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def get_llm_timeout() -> float:
    raw = os.environ.get("RL_LLM_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_LLM_TIMEOUT


def get_summary_config() -> tuple[str, str] | None:
    """Return (api_key, model) when GEMINI_API_KEY is set and AI is not disabled, else None."""
    load_dotenv()
    if os.environ.get("RL_AI_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return None
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("RL_LLM_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    return key, model


def build_prompt(inc: dict) -> str:
    """Build a concise prompt using ONLY diagnosed incident fields."""
    root = inc.get("root", "unknown")
    evidence = "\n".join(f"- {e}" for e in (inc.get("evidence") or []))
    blast = inc.get("blast") or {}
    affected = ", ".join(blast.get("affected_services") or []) or "none"
    plan = inc.get("plan") or {}
    cmd = plan.get("command") or plan.get("action") or "manual investigation"
    return (
        "Summarize this production incident in 2-3 clear sentences for an on-call engineer. "
        "Mention the root cause, the customer impact/blast radius, and the suggested action. "
        "Do not invent facts beyond what is listed.\n\n"
        f"Root cause: {root}\n"
        f"Evidence:\n{evidence}\n"
        f"Blast radius: affected services=[{affected}], "
        f"users_affected={blast.get('users_affected', 0)}/{blast.get('users_active', 0)}, "
        f"failed_requests={blast.get('failed_requests', 0)}\n"
        f"Suggested plan: {cmd} ({plan.get('runbook_title') or plan.get('rationale') or ''})"
    )


def summarize_incident(inc: dict, client: httpx.Client | None = None) -> tuple[str | None, str | None]:
    """Call Gemini generateContent with RL_LLM_TIMEOUT (default 12 s) and one retry; return (text, model) or (None, None)."""
    cfg = get_summary_config()
    if cfg is None:
        return None, None
    key, model = cfg
    timeout_s = get_llm_timeout()
    prompt = build_prompt(inc)
    url = GEMINI_URL.format(model=model)
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    headers = {"x-goog-api-key": key}

    def _post(c: httpx.Client) -> httpx.Response:
        return c.post(url, json=body, headers=headers, timeout=timeout_s)

    for attempt in range(2):
        try:
            if client is None:
                with httpx.Client(timeout=timeout_s) as c:
                    resp = _post(c)
            else:
                resp = _post(client)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == 0:
                    continue
                return None, None
            resp.raise_for_status()
            data = resp.json()
            parts = data["candidates"][0]["content"]["parts"]
            text = " ".join(str(p.get("text", "")).strip() for p in parts if p.get("text")).strip()
            if not text:
                return None, None
            return text, model
        except httpx.TimeoutException:
            if attempt == 0:
                continue
            return None, None
        except Exception:
            return None, None
    return None, None
