"""Reads the team's documentation: architecture diagram and runbooks (PDF).

Diagram parsing works on vector PDFs: boxes (rectangles) containing a service
name, lines between boxes, and a filled triangle at the arrow head. The
service a line points at (the end nearest an arrow head) is the dependency.
"""
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber


# ---------------------------------------------------------------- topology
@dataclass
class Topology:
    services: list
    edges: list                       # (caller, callee)
    source: str = ""

    def deps(self, svc):
        return [b for a, b in self.edges if a == svc]

    def callers(self, svc):
        return [a for a, b in self.edges if b == svc]

    def upstream_closure(self, svc):
        seen, stack = set(), [svc]
        while stack:
            for c in self.callers(stack.pop()):
                if c not in seen:
                    seen.add(c)
                    stack.append(c)
        return seen


def parse_architecture_pdf(path: Path) -> Topology:
    with pdfplumber.open(str(path)) as pdf:
        page = pdf.pages[0]
        words = page.extract_words()
        nodes = {}
        for r in page.rects:
            inside = [w["text"] for w in words
                      if w["x0"] >= r["x0"] - 1 and w["x1"] <= r["x1"] + 1
                      and w["top"] >= r["top"] - 1 and w["bottom"] <= r["bottom"] + 1]
            if inside:
                name = " ".join(inside).strip().lower()
                nodes[name] = r
        heads = []
        for cv in page.curves:
            pts = cv["pts"]
            if 3 <= len(pts) <= 5:
                heads.append((sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)))

        def nearest_node(x, y):
            best, bd = None, 1e9
            for name, r in nodes.items():
                dx = max(r["x0"] - x, 0, x - r["x1"])
                dy = max(r["top"] - y, 0, y - r["bottom"])
                d = math.hypot(dx, dy)
                if d < bd:
                    best, bd = name, d
            return best, bd

        edges = []
        for ln in page.lines:
            (ax, ay), (bx, by) = ln["pts"][0], ln["pts"][-1]
            da = min((math.hypot(ax - hx, ay - hy) for hx, hy in heads), default=1e9)
            db = min((math.hypot(bx - hx, by - hy) for hx, hy in heads), default=1e9)
            if min(da, db) > 25:
                continue  # not an arrow
            (tx, ty), (hx, hy) = ((ax, ay), (bx, by)) if db < da else ((bx, by), (ax, ay))
            src, d1 = nearest_node(tx, ty)
            dst, d2 = nearest_node(hx, hy)
            if src and dst and src != dst and d1 < 30 and d2 < 30:
                edges.append((src, dst))
    return Topology(services=sorted(nodes), edges=sorted(set(edges)), source=str(path))


# ---------------------------------------------------------------- runbooks
@dataclass
class Runbook:
    id: str
    title: str
    service: str
    symptoms: str
    diagnosis: str
    remediation: str
    action: str
    path: str
    text: str = field(repr=False, default="")


def _field(text, name, nxt):
    m = re.search(rf"{name}:\s*(.*?)(?=\n(?:{nxt}):|\Z)", text, re.S)
    return " ".join(m.group(1).split()) if m else ""


def parse_runbook_pdf(path: Path) -> Runbook:
    with pdfplumber.open(str(path)) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
    action = re.search(r"ACTION:\s*([a-z]+)\s+([a-z0-9_-]+)", text)
    return Runbook(
        id=_field(text, "Runbook", "Title") or Path(path).stem,
        title=_field(text, "Title", "Service"),
        service=_field(text, "Service", "Symptoms").lower(),
        symptoms=_field(text, "Symptoms", "Diagnosis"),
        diagnosis=_field(text, "Diagnosis", "Remediation"),
        remediation=_field(text, "Remediation", "ACTION"),
        action=f"{action.group(1)} {action.group(2)}" if action else "",
        path=str(path), text=text)


_TOKEN = re.compile(r"[a-z][a-z0-9_]+")
_STOP = set("the a an and or of to in on is are be it its with for from at by if not no do this that "
            "then only once their they them own".split())


def _tokens(s):
    return [t for t in _TOKEN.findall(s.lower()) if t not in _STOP]


class RunbookIndex:
    """TF-IDF retrieval over runbooks, boosted when the runbook names the root service."""

    def __init__(self, runbooks):
        self.runbooks = runbooks
        docs = [_tokens(f"{r.title} {r.symptoms} {r.diagnosis}") for r in runbooks]
        df = Counter(t for d in docs for t in set(d))
        n = len(docs)
        self.idf = {t: math.log((1 + n) / (1 + c)) + 1 for t, c in df.items()}
        self.vecs = [self._vec(d) for d in docs]

    def _vec(self, toks):
        tf = Counter(toks)
        v = {t: c * self.idf.get(t, 1.0) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    def search(self, service: str, query: str, k: int = 3):
        q = self._vec(_tokens(query))
        scored = []
        for rb, v in zip(self.runbooks, self.vecs):
            sim = sum(q[t] * v.get(t, 0.0) for t in q)
            boost = 0.35 if rb.service == service else 0.0
            scored.append((sim + boost, sim, rb))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]


def load_runbooks(folder: Path) -> RunbookIndex:
    return RunbookIndex([parse_runbook_pdf(p) for p in sorted(Path(folder).glob("*.pdf"))])
