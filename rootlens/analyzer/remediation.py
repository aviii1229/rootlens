"""Turns a diagnosis + matching runbook into a fix plan, and runs it ONLY on approval.

A plan states exactly what will run, what it changes, the expected impact and
how recovery will be checked. Plans are rebuilt while evidence changes; an
approval for an outdated plan id is refused, so the engineer always approves
what they actually saw.
"""
import hashlib
import threading
import time


def build_plan(incident, runbook_index, current_versions: dict):
    matches = runbook_index.search(incident.root, incident.signature, k=3)
    incident.runbooks = [{"id": rb.id, "title": rb.title, "service": rb.service, "score": round(s, 2),
                          "action": rb.action, "path": rb.path} for s, _, rb in matches]
    if not matches or matches[0][0] < 0.4:
        return _manual(incident, "No runbook matches this incident well enough; investigate manually.")
    score, _, rb = matches[0]
    verb, _, target = rb.action.partition(" ")
    warnings = []
    if target != incident.root:
        warnings.append(f"Runbook acts on {target}, but the diagnosed root cause is {incident.root}.")
    if verb == "rollback":
        if not incident.deploy:
            return _manual(incident, f"{rb.id} suggests a rollback but no recent deploy of {target} was seen.", rb)
        to = incident.deploy["from"]
        plan = {"action": "rollback", "service": target, "to_version": to,
                "command": f"rootlens-ctl rollback {target} --to {to}",
                "steps": [f"Stop {target} {current_versions.get(target, '?')} gracefully",
                          f"Start {target} {to} (last known-good version)",
                          f"Wait until {target} /health responds"],
                "changes": f"{target}: {current_versions.get(target, '?')} -> {to}. No other service is touched.",
                "impact": f"{target} is unavailable for about 1-3 s while it restarts; in-flight requests to it fail."}
    elif verb == "restart":
        plan = {"action": "restart", "service": target,
                "command": f"rootlens-ctl restart {target}",
                "steps": [f"Stop {target} (graceful, force after 5 s)",
                          f"Start {target} {current_versions.get(target, '?')} (same version)",
                          f"Wait until {target} /health responds"],
                "changes": f"Restarts the {target} process. Clears its in-memory state (connections, caches). "
                           f"Version unchanged.",
                "impact": f"{target} is unavailable for about 1-3 s; in-flight requests to it fail."}
    else:
        return _manual(incident, f"{rb.id} recommends a manual action: {rb.remediation}", rb)
    plan.update({"runbook": rb.id, "runbook_title": rb.title, "runbook_score": round(score, 2),
                 "rationale": rb.remediation, "warnings": warnings, "automatable": True,
                 "verify": f"Resolved when {incident.root} is no longer anomalous and gateway error rate "
                           f"stays below 5% for 5 s."})
    plan["id"] = _plan_id(incident.id, plan)
    return plan


def _manual(incident, reason, rb=None):
    plan = {"action": "manual", "service": incident.root, "automatable": False, "command": None,
            "steps": [reason], "changes": "Nothing runs automatically.", "impact": "-",
            "runbook": rb.id if rb else None, "runbook_title": rb.title if rb else None,
            "rationale": reason, "warnings": [], "verify": "-"}
    plan["id"] = _plan_id(incident.id, plan)
    return plan


def _plan_id(inc_id, plan):
    key = f"{inc_id}|{plan['action']}|{plan['service']}|{plan.get('to_version')}"
    return hashlib.sha1(key.encode()).hexdigest()[:10]


class Executor:
    """Runs an approved plan against the orchestrator, in a background thread."""

    def __init__(self, orchestrator, engine, on_audit=None):
        self.orch, self.engine = orchestrator, engine
        self.on_audit = on_audit
        self.audit = []   # every approval / rejection / execution, for the report

    def approve(self, plan_id: str, approver: str = "on-call engineer"):
        with self.engine.lock:
            inc = self.engine.incident
            if inc is None or inc.plan is None:
                return False, "No open incident with a plan."
            if inc.plan["id"] != plan_id:
                return False, "The plan changed since you looked at it. Review the new plan and approve again."
            if not inc.plan["automatable"]:
                return False, "This plan is manual; nothing can be executed."
            if inc.status != "open":
                return False, f"Incident is already {inc.status}."
            plan = dict(inc.plan)
            inc.status = "fixing"
            inc.fix_started_at = time.time()
            inc.timeline.append((inc.fix_started_at, f"Fix approved by {approver}: {plan['command']}"))
            entry = {"ts": inc.fix_started_at, "incident": inc.id, "plan": plan["id"],
                     "decision": "approved", "by": approver, "command": plan["command"]}
            self.audit.append(entry)
        if self.on_audit:
            self.on_audit(dict(entry))
        threading.Thread(target=self._run, args=(inc, plan), daemon=True).start()
        return True, "Approved. Executing."

    def reject(self, plan_id: str, approver: str = "on-call engineer"):
        with self.engine.lock:
            inc = self.engine.incident
            now = time.time()
            entry = {"ts": now, "incident": inc.id if inc else None, "plan": plan_id,
                     "decision": "rejected", "by": approver}
            self.audit.append(entry)
            if inc:
                inc.timeline.append((now, f"Plan {plan_id} rejected by {approver}"))
        if self.on_audit:
            self.on_audit(dict(entry))
        return True, "Rejected. Nothing was run."

    def dismiss(self, approver: str = "on-call engineer"):
        with self.engine.lock:
            inc = self.engine.incident
            if inc is None or inc.status != "open":
                return False, "No open incident to dismiss."
            now = time.time()
            plan_id = (inc.plan or {}).get("id") or inc.id
            inc.status = "dismissed"
            inc.recovered_at = now
            inc.plan = None
            inc.timeline.append((now, f"Dismissed as false alarm by {approver}"))
            entry = {"ts": now, "incident": inc.id, "plan": plan_id,
                     "decision": "dismissed", "by": approver}
            self.audit.append(entry)
            self.engine.resolved.append(inc)
            self.engine.incident = None
            self.engine.cooldown_until = now + 4.0
            self.engine._no_anom_since = None
        if self.on_audit:
            self.on_audit(dict(entry))
        return True, f"Dismissed by {approver}."

    def _run(self, inc, plan):
        try:
            if plan["action"] == "rollback":
                self.orch.rollback(plan["service"], plan["to_version"])
            elif plan["action"] == "restart":
                self.orch.restart(plan["service"])
            with self.engine.lock:
                inc.fix_done_at = time.time()
                inc.timeline.append((inc.fix_done_at, f"Fix executed: {plan['command']} - waiting for recovery"))
        except Exception as e:  # noqa: BLE001 - report any failure to the engineer
            with self.engine.lock:
                inc.status = "open"
                inc.timeline.append((time.time(), f"Fix FAILED: {e!r}"))
