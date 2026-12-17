"""Reads the team's documentation: architecture diagram and runbooks (PDF or image).

Diagram parsing works on vector PDFs (boxes, lines, arrow heads) and on PNG/JPG
images via OpenCV contour/line detection and Tesseract OCR. The service a line
points at (the end nearest an arrow head) is the dependency.
"""
import math
import os
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber

IMAGE_EXTS = {".png", ".jpg", ".jpeg"}
LOW_OCR_CONFIDENCE = 70.0


class _TesseractMissing(RuntimeError):
    pass


def _configure_tesseract(pytesseract):
    if shutil.which("tesseract"):
        return
    win_default = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if win_default.exists():
        pytesseract.pytesseract.tesseract_cmd = str(win_default)


def _ocr_image(rgb_img, config: str = "") -> tuple[str, float]:
    import pytesseract

    _configure_tesseract(pytesseract)
    try:
        data = pytesseract.image_to_data(rgb_img, config=config, output_type=pytesseract.Output.DICT)
        text = pytesseract.image_to_string(rgb_img, config=config)
    except (pytesseract.TesseractNotFoundError, OSError) as exc:
        raise _TesseractMissing("Tesseract OCR binary not found; install Tesseract and add it to PATH.") from exc
    confs = []
    for c, t in zip(data.get("conf", []), data.get("text", [])):
        if str(t).strip():
            try:
                val = float(c)
            except (TypeError, ValueError):
                continue
            if val >= 0:
                confs.append(val)
    mean_conf = round(sum(confs) / len(confs), 1) if confs else 0.0
    return text, mean_conf


# ---------------------------------------------------------------- topology
@dataclass
class Topology:
    services: list
    edges: list                       # (caller, callee)
    source: str = ""
    method: str = "PDF vector"
    warnings: list = field(default_factory=list)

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
    return Topology(services=sorted(nodes), edges=sorted(set(edges)), source=str(path), method="PDF vector")


def _box_iou(a, b):
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    union = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - inter
    return inter / union if union else 0.0


def parse_architecture_image(path: Path) -> Topology:
    import cv2
    import numpy as np

    bgr = cv2.imread(str(path))
    if bgr is None:
        raise ValueError(f"Could not read diagram image: {path}")
    img_h, img_w = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    _, bw = cv2.threshold(gray, 200, 255, cv2.THRESH_BINARY_INV)
    contours, _ = cv2.findContours(bw, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)

    raw_boxes = []
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        area = cv2.contourArea(cnt)
        if w < 40 or h < 25 or w > img_w * 0.6 or h > img_h * 0.5:
            continue
        if area / (w * h) <= 0.85:
            continue
        approx = cv2.approxPolyDP(cnt, 0.03 * cv2.arcLength(cnt, True), True)
        if len(approx) == 4:
            raw_boxes.append((x, y, x + w, y + h))

    # Deduplicate inner/outer contours of the same box (keep smaller/inner box)
    raw_boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    deduped = []
    for box in raw_boxes:
        if any(_box_iou(box, kept) > 0.7 for kept in deduped):
            continue
        deduped.append(box)

    nodes = {}
    low_conf = []
    try:
        for x0, y0, x1, y1 in deduped:
            pad = min(4, (x1 - x0) // 6, (y1 - y0) // 6)
            roi = bgr[y0 + pad:y1 - pad, x0 + pad:x1 - pad]
            if roi.size == 0:
                continue
            rgb = cv2.cvtColor(roi, cv2.COLOR_BGR2RGB)
            if rgb.shape[0] < 60:
                rgb = cv2.resize(rgb, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
            text, conf = _ocr_image(rgb, config="--psm 7")
            name = " ".join(text.split()).strip().lower()
            if name:
                nodes[name] = (x0, y0, x1, y1)
                if conf < LOW_OCR_CONFIDENCE:
                    low_conf.append(f"{name} ({conf:.0f}%)")
    except _TesseractMissing as exc:
        return Topology(services=[], edges=[], source=str(path), method="image OCR", warnings=[str(exc)])

    arrows = bw.copy()
    for x0, y0, x1, y1 in deduped:
        cv2.rectangle(arrows, (max(0, x0 - 4), max(0, y0 - 4)), (min(img_w, x1 + 4), min(img_h, y1 + 4)), 0, -1)

    num, labels, stats, _ = cv2.connectedComponentsWithStats(arrows)
    clean = np.zeros_like(arrows)
    for idx in range(1, num):
        if stats[idx, cv2.CC_STAT_WIDTH] >= 35 or stats[idx, cv2.CC_STAT_HEIGHT] >= 35:
            clean[labels == idx] = 255

    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    heads_mask = cv2.morphologyEx(clean, cv2.MORPH_OPEN, k)
    h_cnts, _ = cv2.findContours(heads_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    heads = []
    for cnt in h_cnts:
        m = cv2.moments(cnt)
        if m["m00"] > 20:
            heads.append((m["m10"] / m["m00"], m["m01"] / m["m00"]))

    def nearest_node(px, py):
        best, bd = None, 1e9
        for name, (x0, y0, x1, y1) in nodes.items():
            dx = max(x0 - px, 0, px - x1)
            dy = max(y0 - py, 0, py - y1)
            d = math.hypot(dx, dy)
            if d < bd:
                best, bd = name, d
        return best, bd

    raw_lines = cv2.HoughLinesP(clean, 1, np.pi / 180, threshold=40, minLineLength=40, maxLineGap=25)
    segs = raw_lines.reshape(-1, 4) if raw_lines is not None else []
    edges = set()
    unmatched_pairs = set()
    for x1, y1, x2, y2 in segs:
        da = min((math.hypot(x1 - hx, y1 - hy) for hx, hy in heads), default=1e9)
        db = min((math.hypot(x2 - hx, y2 - hy) for hx, hy in heads), default=1e9)
        if min(da, db) > 35:
            s1, d1 = nearest_node(x1, y1)
            s2, d2 = nearest_node(x2, y2)
            if s1 and s2 and s1 != s2 and d1 < 45 and d2 < 45:
                unmatched_pairs.add(tuple(sorted((s1, s2))))
            continue
        (tx, ty), (hx, hy) = ((x1, y1), (x2, y2)) if db < da else ((x2, y2), (x1, y1))
        src, d1 = nearest_node(tx, ty)
        dst, d2 = nearest_node(hx, hy)
        if src and dst and src != dst and d1 < 45 and d2 < 45:
            edges.add((src, dst))

    warnings = []
    if not nodes:
        warnings.append("No service boxes detected in diagram image.")
    if low_conf:
        warnings.append(f"Low OCR confidence (< {LOW_OCR_CONFIDENCE:.0f}%) on diagram labels: {', '.join(low_conf)}.")
    if len(nodes) > 1 and len(edges) < len(nodes) - 1:
        warnings.append(f"Fewer dependency edges ({len(edges)}) detected than expected for {len(nodes)} services.")
    connected = {s for e in edges for s in e}
    isolated = sorted(s for s in nodes if s not in connected)
    if len(nodes) > 1 and isolated:
        warnings.append(f"Isolated service box(es) with no detected dependencies: {', '.join(isolated)}.")
    missing_heads = [p for p in sorted(unmatched_pairs) if p not in edges and (p[1], p[0]) not in edges]
    if missing_heads:
        warnings.append(
            "Detected connection line(s) without clear arrowheads between: "
            + ", ".join(f"{a}-{b}" for a, b in missing_heads) + "."
        )
    return Topology(
        services=sorted(nodes),
        edges=sorted(edges),
        source=str(path),
        method="image OCR",
        warnings=warnings,
    )


def load_architecture(docs_dir: Path, source: str | None = None) -> Topology:
    mode = (source or os.environ.get("RL_DOCS_SOURCE", "auto")).strip().lower()
    pdf_path = Path(docs_dir) / "architecture.pdf"
    img_candidates = [Path(docs_dir) / f"architecture{ext}" for ext in (".png", ".jpg", ".jpeg")]
    img_path = next((p for p in img_candidates if p.exists()), None)

    if mode == "image":
        if img_path is None:
            raise FileNotFoundError(f"No architecture image found in {docs_dir}")
        return parse_architecture_image(img_path)
    if mode == "pdf" or pdf_path.exists():
        return parse_architecture_pdf(pdf_path)
    if img_path is not None:
        return parse_architecture_image(img_path)
    return parse_architecture_pdf(pdf_path)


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
    source_type: str = "pdf"
    ocr_conf: float | None = None
    warnings: list = field(default_factory=list)


def _field(text, name, nxt):
    m = re.search(rf"{name}:\s*(.*?)(?=\n(?:{nxt}):|\Z)", text, re.S)
    return " ".join(m.group(1).split()) if m else ""


def _parse_runbook_text(text: str, path: Path, source_type: str,
                        ocr_conf: float | None = None, warnings: list | None = None) -> Runbook:
    norm = text.replace("\r\n", "\n")
    action = re.search(r"ACTION:\s*([a-z]+)\s+([a-z0-9_-]+)", norm)
    rb = Runbook(
        id=_field(norm, "Runbook", "Title") or Path(path).stem,
        title=_field(norm, "Title", "Service"),
        service=_field(norm, "Service", "Symptoms").lower(),
        symptoms=_field(norm, "Symptoms", "Diagnosis"),
        diagnosis=_field(norm, "Diagnosis", "Remediation"),
        remediation=_field(norm, "Remediation", "ACTION"),
        action=f"{action.group(1)} {action.group(2)}" if action else "",
        path=str(path),
        text=norm,
        source_type=source_type,
        ocr_conf=ocr_conf,
        warnings=list(warnings or []),
    )
    if source_type == "image":
        if ocr_conf is not None and ocr_conf < LOW_OCR_CONFIDENCE:
            rb.warnings.append(f"{Path(path).name}: low OCR confidence ({ocr_conf:.0f}%).")
        if not rb.action:
            rb.warnings.append(f"{Path(path).name}: could not parse ACTION from OCR text.")
    return rb


def parse_runbook_pdf(path: Path) -> Runbook:
    with pdfplumber.open(str(path)) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
    return _parse_runbook_text(text, path, source_type="pdf")


def parse_runbook_image(path: Path) -> Runbook:
    import cv2

    bgr = cv2.imread(str(path))
    if bgr is None:
        raise ValueError(f"Could not read runbook image: {path}")
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    try:
        text, conf = _ocr_image(rgb)
    except _TesseractMissing as exc:
        return Runbook(
            id=Path(path).stem, title="", service="", symptoms="", diagnosis="",
            remediation="", action="", path=str(path), text="",
            source_type="image", ocr_conf=0.0, warnings=[f"{Path(path).name}: {exc}"],
        )
    return _parse_runbook_text(text, path, source_type="image", ocr_conf=conf)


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


def load_runbooks(folder: Path, prefer: str | None = None) -> RunbookIndex:
    mode = (prefer or os.environ.get("RL_DOCS_SOURCE", "auto")).strip().lower()
    by_stem: dict[str, Path] = {}
    for p in sorted(Path(folder).iterdir()):
        ext = p.suffix.lower()
        if ext != ".pdf" and ext not in IMAGE_EXTS:
            continue
        cur = by_stem.get(p.stem)
        if cur is None:
            by_stem[p.stem] = p
        elif mode == "image" and ext in IMAGE_EXTS and cur.suffix.lower() == ".pdf":
            by_stem[p.stem] = p
        elif mode in ("auto", "pdf") and ext == ".pdf" and cur.suffix.lower() in IMAGE_EXTS:
            by_stem[p.stem] = p
    chosen = sorted(by_stem.values(), key=lambda p: p.name)
    rbs = [parse_runbook_pdf(p) if p.suffix.lower() == ".pdf" else parse_runbook_image(p) for p in chosen]
    return RunbookIndex(rbs)
