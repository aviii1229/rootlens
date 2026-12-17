"""Anomaly detection, root-cause ranking and blast radius.

Inputs:  log events (dicts) from every service + the topology read from the
         architecture diagram.
Output:  per-service health, and when the evidence is strong enough, an Incident
         naming the service that failed first, with evidence and blast radius.

Why the loudest service is not taken as the root cause: every log line says
whether a failure was the service's own (internal error, slow own work) or was
caused by a named dependency. The root cause is the anomalous service whose
problems are its own, that does not blame an anomalous dependency, that its
callers blame, and that went bad first.
"""
import copy
import threading
import time
import uuid
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime

WINDOW = 4.0          # seconds of recent logs used to judge current health
WARMUP = 12.0         # seconds of healthy traffic needed to learn a baseline
SILENCE = 3.0         # no logs for this long = silent
HISTORY = 180.0       # seconds of events kept in memory
PAUSE_GAP = 5.0       # tick gap above this indicates sleep/pause
SELF_RESOLVE_S = 20.0 # close open incident if no service is anomalous for this long


def _p95(xs):
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(0.95 * len(xs)))]


@dataclass
class Baseline:
    rate: float = 0.0
    err: float = 0.0
    p95: float = 0.0
    samples: int = 0

    def update(self, rate, err, p95, alpha=0.1):
        if self.samples == 0:
            self.rate, self.err, self.p95 = rate, err, p95
        else:
            self.rate += alpha * (rate - self.rate)
            self.err += alpha * (err - self.err)
            self.p95 += alpha * (p95 - self.p95)
        self.samples += 1


@dataclass
class Health:
    service: str
    requests: int = 0
    errors: int = 0
    err_rate: float = 0.0
    p95: float = 0.0
    warnings: int = 0
    silent_for: float = 0.0
    anomalies: list = field(default_factory=list)   # "errors" | "latency" | "silent"
    state: str = "learning"                          # learning|healthy|anomalous|idle
    version: str = ""

    @property
    def anomalous(self):
        return bool(self.anomalies)


@dataclass
class Incident:
    id: str
    root: str
    onset: float
    diagnosed_at: float
    confidence: float
    evidence: list
    ranking: list
    loudest: dict
    blast: dict
    signature: str
    deploy: dict | None
    status: str = "open"          # open | fixing | resolved
    plan: dict | None = None
    runbooks: list = field(default_factory=list)
    fix_started_at: float | None = None
    fix_done_at: float | None = None
    recovered_at: float | None = None
    timeline: list = field(default_factory=list)
    ai_summary: str | None = None
    ai_model: str | None = None
    ai_status: str = ""          # "" | loading | ready | failed


class Engine:
    def __init__(self, topology, clock=time.time, mono_clock=time.monotonic):
        self.topo = topology
        self.clock = clock
        self.mono_clock = mono_clock
        self.events: dict[str, deque] = defaultdict(deque)
        self.last_seen: dict[str, float] = {}
        self.first_seen: dict[str, float] = {}
        self.versions: dict[str, list] = defaultdict(list)   # [(ts, version)]
        self.baselines: dict[str, Baseline] = defaultdict(Baseline)
        self.lock = threading.RLock()
        self.health: dict[str, Health] = {}
        self.incident: Incident | None = None
        self.resolved: list[Incident] = []
        self._streak = (None, 0)
        self.cooldown_until = 0.0
        self._last_tick_wall: float | None = None
        self._last_tick_mono: float | None = None
        self.paused_until: float = 0.0
        self._no_anom_since: float | None = None

    # ------------------------------------------------------------ ingest
    def add(self, ev: dict):
        svc = ev["service"]
        ts = float(ev["ts"])
        with self.lock:
            self.events[svc].append(ev)
            self.last_seen[svc] = max(ts, self.last_seen.get(svc, 0))
            self.first_seen.setdefault(svc, ts)
            if ev.get("event") == "start":
                v = self.versions[svc]
                if not v or v[-1][1] != ev.get("version"):
                    v.append((ts, ev.get("version")))
            if ev.get("version") and not self.versions[svc]:
                self.versions[svc].append((ts, ev["version"]))

    def _recent(self, svc, now, span):
        return [e for e in self.events[svc] if e["ts"] >= now - span]

    @staticmethod
    def _start(e):
        return e["ts"] - e.get("latency_ms", 0) / 1000.0

    # ------------------------------------------------------------ health
    def _health(self, svc, now):
        h = Health(service=svc)
        evs = self._recent(svc, now, WINDOW)
        reqs = [e for e in evs if "status" in e]
        h.requests = len(reqs)
        h.errors = sum(1 for e in reqs if e["status"] >= 500)
        h.err_rate = h.errors / len(reqs) if reqs else 0.0
        h.p95 = _p95([e.get("latency_ms", 0) for e in reqs])
        h.warnings = sum(1 for e in evs if e.get("level") == "WARN")
        h.silent_for = now - self.last_seen.get(svc, now)
        h.version = self.versions[svc][-1][1] if self.versions[svc] else ""
        b = self.baselines[svc]
        learned = (
            b.samples > 0
            and now - self.first_seen.get(svc, now) >= WARMUP
            and now >= self.paused_until
        )
        if not learned:
            h.state = "learning"
            return h
        h.state = "healthy"
        if h.errors >= 3 and h.err_rate >= max(0.15, b.err + 0.1):
            h.anomalies.append("errors")
        if len(reqs) >= 3 and h.p95 > max(3 * b.p95, b.p95 + 250):
            h.anomalies.append("latency")
        if h.silent_for >= SILENCE and b.rate >= 1.0:
            h.anomalies.append("silent")
        return h

    def _blame(self, now):
        """(caller, dependency) -> {"count", "kinds"} from dependency errors."""
        blame = defaultdict(lambda: {"count": 0, "kinds": Counter()})
        for svc in self.events:
            for e in self._recent(svc, now, WINDOW):
                if e.get("kind") == "dependency_error":
                    b = blame[(svc, e["dependency"])]
                    b["count"] += 1
                    b["kinds"][e.get("dep_error", "")] += 1
        return blame

    def _onset(self, svc, h, now):
        if "silent" in h.anomalies or "unreachable" in h.anomalies:
            return self.last_seen.get(svc, now)
        b = self.baselines[svc]
        lat_thr = max(3 * b.p95, b.p95 + 250)
        bad = sorted(self._start(e) for e in self._recent(svc, now, 60)
                     if "status" in e and (e["status"] >= 500 or e.get("latency_ms", 0) > lat_thr))
        if not bad:
            return now
        onset = bad[-1]
        for t in reversed(bad[:-1]):
            if onset - t > 3.0:
                break
            onset = t
        return onset

    def _handle_pause(self, now: float):
        cutoff = now - 1.0
        for svc in list(self.events):
            fresh = deque(e for e in self.events[svc] if e["ts"] >= cutoff)
            if fresh:
                self.events[svc] = fresh
            else:
                del self.events[svc]
        self.last_seen = {s: t for s, t in self.last_seen.items() if t >= cutoff}
        self.first_seen = {s: self.events[s][0]["ts"] for s in self.events if self.events[s]}
        self.paused_until = now + WARMUP
        self._streak = (None, 0)
        self._no_anom_since = None

    # ------------------------------------------------------------ evaluate
    def tick(self):
        now = self.clock()
        mono_now = self.mono_clock()
        with self.lock:
            if self._last_tick_wall is not None and (
                abs(now - self._last_tick_wall) > PAUSE_GAP
                or (mono_now - self._last_tick_mono) > PAUSE_GAP
            ):
                self._handle_pause(now)
            self._last_tick_wall = now
            self._last_tick_mono = mono_now
            for svc in self.events:
                while self.events[svc] and self.events[svc][0]["ts"] < now - HISTORY:
                    self.events[svc].popleft()
            services = sorted(set(self.topo.services) | set(self.events))
            blame = self._blame(now)
            health = {s: self._health(s, now) for s in services}

            # A silent service is only a failure if callers cannot reach it.
            # Otherwise it is just starved of traffic by an upstream failure.
            for s, h in health.items():
                if "silent" in h.anomalies:
                    reached = any(b["kinds"].get("connection_refused") or b["kinds"].get("timeout")
                                  for (c, d), b in blame.items() if d == s)
                    if not reached:
                        h.anomalies.remove("silent")
                        h.state = "idle"
            # Callers getting "connection refused" means the service is down now,
            # even before its silence becomes long enough to notice.
            for s, h in health.items():
                refused = sum(b["kinds"].get("connection_refused", 0)
                              for (c, d), b in blame.items() if d == s)
                if refused >= 3 and h.state != "learning" and "silent" not in h.anomalies \
                        and h.errors < refused:
                    h.anomalies.append("unreachable")
            for s, h in health.items():
                if h.state != "learning" and h.state != "idle":
                    h.state = "anomalous" if h.anomalous else "healthy"
                # learn baselines only from healthy periods with no open incident
                b = self.baselines[s]
                normal = (h.state == "learning" or
                          (h.p95 <= 2 * b.p95 + 50 and h.err_rate <= b.err + 0.05))
                if h.state in ("healthy", "learning") and normal and self.incident is None and h.requests:
                    b.update(h.requests / WINDOW, h.err_rate, h.p95)
            self.health = health
            ranking = self._rank(health, blame, now)
            self._lifecycle(ranking, health, blame, now)
            return ranking

    def _rank(self, health, blame, now):
        anomalous = [s for s, h in health.items() if h.anomalous]
        if not anomalous:
            return []
        onsets = {s: self._onset(s, health[s], now) for s in anomalous}
        first, last = min(onsets.values()), max(onsets.values())
        span = max(last - first, 1e-6)
        out = []
        for s in anomalous:
            h = health[s]
            evs = [e for e in self._recent(s, now, WINDOW) if "status" in e]
            lat_thr = max(3 * self.baselines[s].p95, self.baselines[s].p95 + 250)
            bad = [e for e in evs if e["status"] >= 500 or e.get("latency_ms", 0) > lat_thr]
            dep_anom = {d for d in self.topo.deps(s) if health.get(d) and health[d].anomalous}
            own = [e for e in bad if e.get("kind") != "dependency_error"]
            if "silent" in h.anomalies or "unreachable" in h.anomalies:
                self_ratio = 1.0   # it cannot be reached at all: the failure is its own
            elif bad:
                # a slow request that succeeded is only "own" if no dependency is anomalous
                own = [e for e in own if e["status"] >= 500 or not dep_anom]
                self_ratio = len(own) / len(bad)
            else:
                self_ratio = 0.0
            blames_dep = any(blame.get((s, d), {}).get("count", 0) > 0 for d in dep_anom)
            callers = self.topo.callers(s)
            blamers = [c for c in callers if blame.get((c, s), {}).get("count", 0) > 0]
            blamed = (len(blamers) / len(callers)) if callers else 0.0
            earliness = 1.0 - (onsets[s] - first) / span if len(anomalous) > 1 else 1.0
            score = 0.5 * self_ratio + 0.2 * (0 if blames_dep else 1) + 0.15 * earliness + 0.15 * blamed
            out.append({"service": s, "score": round(score, 3), "self_ratio": round(self_ratio, 2),
                        "blames_anomalous_dependency": blames_dep, "blamed_by": blamers,
                        "onset": onsets[s], "anomalies": list(h.anomalies), "errors": h.errors})
        out.sort(key=lambda r: (-r["score"], r["onset"]))
        return out

    def _has_concrete_symptom(self, svc: str, h: Health, blame: dict, now: float) -> bool:
        own_errors = sum(
            1 for e in self._recent(svc, now, WINDOW)
            if e.get("status", 0) >= 500 and e.get("kind") != "dependency_error"
        )
        if "errors" in h.anomalies and own_errors > 0:
            return True
        if "latency" in h.anomalies:
            return True
        caller_fail = sum(
            b["kinds"].get("connection_refused", 0) + b["kinds"].get("timeout", 0)
            for (_c, d), b in blame.items() if d == svc
        )
        return ("silent" in h.anomalies or "unreachable" in h.anomalies) and caller_fail >= 2

    # ------------------------------------------------------------ incident
    def _lifecycle(self, ranking, health, blame, now):
        inc = self.incident
        if inc is None:
            if now < self.cooldown_until or not ranking:
                self._streak = (None, 0)
                return
            top = ranking[0]
            margin = top["score"] - (ranking[1]["score"] if len(ranking) > 1 else 0)
            h_top = health.get(top["service"], Health(top["service"]))
            if top["score"] >= 0.65 and margin >= 0.2 and self._has_concrete_symptom(top["service"], h_top, blame, now):
                name, n = self._streak
                self._streak = (top["service"], n + 1 if name == top["service"] else 1)
                if self._streak[1] >= 2:
                    self._open(ranking, health, blame, now)
            else:
                self._streak = (None, 0)
            return
        # refresh evidence and blast radius while anomalous; self-resolve after 20s healthy
        if inc.status == "open":
            if any(h.anomalous for h in health.values()):
                self._no_anom_since = None
                self._describe(inc, ranking, health, blame, now)
            else:
                if self._no_anom_since is None:
                    self._no_anom_since = now
                elif now - self._no_anom_since >= SELF_RESOLVE_S:
                    inc.status = "cleared without action"
                    inc.recovered_at = now
                    inc.plan = None
                    inc.timeline.append((now, "Cleared without action: no anomalous service for 20 s"))
                    self.resolved.append(inc)
                    self.incident = None
                    self._no_anom_since = None
                    self.cooldown_until = now + 8.0
        if inc.status == "fixing":
            root_ok = not health.get(inc.root, Health(inc.root)).anomalous
            gw = [e for e in self._recent(self._entry(), now, 5.0) if "status" in e]
            gw_err = sum(e["status"] >= 500 for e in gw) / len(gw) if gw else 1.0
            if root_ok and len(gw) >= 5 and gw_err < 0.05 and now - (inc.fix_done_at or now) >= 5.0:
                inc.status = "resolved"
                inc.recovered_at = now
                inc.timeline.append((now, f"Recovered: gateway error rate {gw_err:.0%} over last 5 s"))
                self.resolved.append(inc)
                self.incident = None
                self.cooldown_until = now + 8.0

    def _entry(self):
        callers = {a for a, _ in self.topo.edges}
        callees = {b for _, b in self.topo.edges}
        roots = sorted(callers - callees)
        return roots[0] if roots else "gateway"

    def _open(self, ranking, health, blame, now):
        top = ranking[0]
        inc = Incident(id=uuid.uuid4().hex[:6], root=top["service"], onset=min(r["onset"] for r in ranking),
                       diagnosed_at=now, confidence=0, evidence=[], ranking=[], loudest={}, blast={},
                       signature="", deploy=None)
        inc.timeline.append((inc.onset, "First anomalous log line"))
        inc.timeline.append((now, f"Root cause identified: {inc.root}"))
        self._describe(inc, ranking, health, blame, now)
        self.incident = inc

    def _describe(self, inc, ranking, health, blame, now):
        if ranking:
            inc.ranking = ranking
            top = ranking[0]["score"]
            second = ranking[1]["score"] if len(ranking) > 1 else 0
            if ranking[0]["service"] == inc.root:
                inc.confidence = round(min(1.0, 0.5 * top + 0.5 * (top - second) / max(top, 1e-6)), 2)
            loud = max(ranking, key=lambda r: (r["errors"], r["service"] != inc.root))
            inc.loudest = {"service": loud["service"], "errors": loud["errors"],
                           "is_root": loud["service"] == inc.root}
        root = inc.root
        h = health.get(root, Health(root))
        ev = []
        own_msgs = Counter(e["msg"] for e in self._recent(root, now, 30)
                           if e.get("status", 0) >= 500 and e.get("kind") != "dependency_error")
        if h.silent_for > 0.5 and ("silent" in h.anomalies or "unreachable" in h.anomalies):
            stopped = any(e.get("event") == "stop" for e in self._recent(root, now, 60))
            ev.append(f"{root} has written no logs for {h.silent_for:.1f}s"
                      + ("" if stopped else " and logged no shutdown (looks like a crash)"))
        if h.errors and own_msgs:
            msg, n = own_msgs.most_common(1)[0]
            ev.append(f"{root}: {h.err_rate:.0%} of its requests fail with its own error: \"{msg}\"")
        if "latency" in h.anomalies:
            ev.append(f"{root}: p95 latency {h.p95:.0f} ms vs baseline {self.baselines[root].p95:.0f} ms, "
                      f"with no failing dependency of its own")
        warns = Counter(e["msg"].split(" took")[0] for e in self._recent(root, now, 30) if e.get("level") == "WARN")
        if warns:
            w, n = warns.most_common(1)[0]
            ev.append(f"{root}: {n} warnings like \"{w}\"")
        for (c, d), b in sorted(blame.items(), key=lambda kv: -kv[1]["count"]):
            if d == root:
                kind = b["kinds"].most_common(1)[0][0]
                ev.append(f"{c} reports {b['count']} failures calling {root} ({kind.replace('_', ' ')})")
        dep_anom = [d for d in self.topo.deps(root) if health.get(d) and health[d].anomalous]
        ev.append(f"{root}'s own dependencies are healthy" if not dep_anom
                  else f"note: {root} dependency {', '.join(dep_anom)} also anomalous")
        if inc.loudest and not inc.loudest["is_root"]:
            ev.append(f"Loudest service is {inc.loudest['service']} ({inc.loudest['errors']} errors in "
                      f"{WINDOW:.0f}s) but its failures are caused by its dependencies, not itself")
        # recent deploy?
        vers = self.versions.get(root, [])
        inc.deploy = None
        if len(vers) >= 2 and inc.onset - vers[-1][0] < 300 and vers[-1][0] <= inc.onset + 5:
            inc.deploy = {"from": vers[-2][1], "to": vers[-1][1], "at": vers[-1][0]}
            delta = max(0.0, inc.onset - vers[-1][0])
            if delta < 1.0:
                when = datetime.fromtimestamp(vers[-1][0]).strftime("%H:%M:%S")
                ev.insert(0, f"{root} was deployed {vers[-2][1]} -> {vers[-1][1]} at {when}; "
                             f"errors began immediately after")
            else:
                ev.insert(0, f"{root} was deployed {vers[-2][1]} -> {vers[-1][1]} "
                             f"{delta:.1f}s before the first error")
        inc.evidence = ev
        # signature used for runbook search
        words = [root] + list(h.anomalies)
        words += [m for m, _ in own_msgs.most_common(3)] + list(warns)
        kinds = Counter()
        for (c, d), b in blame.items():
            if d == root:
                kinds.update(b["kinds"])
        words += [k.replace("_", " ") for k in kinds]
        if inc.deploy:
            words += ["deploy", "release", "new version", "exception"]
        if "silent" in h.anomalies or "unreachable" in h.anomalies:
            words += ["stops logging", "down", "connection refused", "crash"]
        if "latency" in h.anomalies:
            words += ["latency", "slow"]
        inc.signature = " ".join(words)
        inc.blast = self._blast(root, inc.onset, health, now)

    def _blast(self, root, onset, health, now):
        up = self.topo.upstream_closure(root)
        affected = sorted(s for s in up if health.get(s) and health[s].anomalous)
        at_risk = sorted(s for s in up if s not in affected)
        entry = self._entry()
        users_failed, users_seen, endpoints = set(), set(), defaultdict(lambda: [0, 0])
        failed = 0
        for e in self.events.get(entry, ()):
            if e["ts"] < onset or "status" not in e:
                continue
            users_seen.add(e.get("user"))
            ep = endpoints[e.get("endpoint", "?")]
            ep[1] += 1
            if e["status"] >= 500:
                failed += 1
                users_failed.add(e.get("user"))
                ep[0] += 1
        return {"root": root, "affected_services": affected, "at_risk_services": at_risk,
                "users_affected": len(users_failed), "users_active": len(users_seen),
                "failed_requests": failed,
                "endpoints": {k: {"failed": v[0], "total": v[1],
                                  "error_rate": round(v[0] / v[1], 3) if v[1] else 0}
                              for k, v in sorted(endpoints.items())}}

    # ------------------------------------------------------------ snapshot
    def snapshot(self):
        now = self.clock()
        with self.lock:
            return {"health": {s: vars(h) | {"anomalous": h.anomalous} for s, h in self.health.items()},
                    "incident": _inc(self.incident),
                    "resolved": [_inc(i) for i in self.resolved[-5:]],
                    "resuming": bool(now < self.paused_until)}


def _inc(i):
    if i is None:
        return None
    d = copy.deepcopy(vars(i))
    d["timeline"] = [{"ts": t, "text": x} for t, x in i.timeline]
    return d
