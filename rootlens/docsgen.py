"""Generates the demo system's 'team documentation' as PDFs:

  docs/architecture.pdf      - service diagram (boxes + arrows, vector PDF)
  docs/runbooks/RB-*.pdf     - how-to guides for known problems

These stand in for the diagrams and runbooks a real team keeps. The analyzer
reads them back from the PDFs; it never imports this module or the config.
Run:  python -m rootlens.docsgen
"""
import argparse
from pathlib import Path

import pdfplumber
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from rootlens.config import DOCS_DIR, SERVICES

LAYOUT = {  # service -> (column x centre, row) on a landscape A4 page
    "gateway": (420, 0),
    "auth": (190, 1), "orders": (420, 1),
    "inventory": (650, 2), "payments": (420, 2),
    "ledger": (420, 3),
}
BOX_W, BOX_H, ROW_GAP, TOP = 130, 46, 115, 470


def _box_center(svc):
    x, row = LAYOUT[svc]
    return x, TOP - row * ROW_GAP


def _edge_point(src, dst):
    """Point on the border of src's box in the direction of dst."""
    (x1, y1), (x2, y2) = _box_center(src), _box_center(dst)
    dx, dy = x2 - x1, y2 - y1
    sx = (BOX_W / 2) / abs(dx) if dx else float("inf")
    sy = (BOX_H / 2) / abs(dy) if dy else float("inf")
    s = min(sx, sy)
    return x1 + dx * s, y1 + dy * s


def make_architecture(path: Path):
    c = canvas.Canvas(str(path), pagesize=landscape(A4))
    c.setTitle("Shop platform - service architecture")
    c.setFont("Helvetica-Bold", 16)
    c.drawString(40, 555, "Shop platform - service architecture (v7)")
    c.setFont("Helvetica", 9)
    c.drawString(40, 540, "Arrows point from caller to the service it depends on. All calls are synchronous HTTP.")
    for svc in LAYOUT:
        x, y = _box_center(svc)
        c.setFillColorRGB(0.92, 0.95, 1.0)
        c.rect(x - BOX_W / 2, y - BOX_H / 2, BOX_W, BOX_H, stroke=1, fill=1)
        c.setFillColorRGB(0, 0, 0)
        c.setFont("Helvetica-Bold", 13)
        c.drawCentredString(x, y - 4, svc)
    import math
    for src, info in SERVICES.items():
        for dst in info["deps"]:
            x1, y1 = _edge_point(src, dst)
            x2, y2 = _edge_point(dst, src)
            ang = math.atan2(y2 - y1, x2 - x1)
            L = 11
            bx, by = x2 - L * math.cos(ang), y2 - L * math.sin(ang)
            c.setLineWidth(1.4)
            c.line(x1, y1, bx, by)
            p = c.beginPath()
            p.moveTo(x2, y2)
            p.lineTo(bx + 5 * math.sin(ang), by - 5 * math.cos(ang))
            p.lineTo(bx - 5 * math.sin(ang), by + 5 * math.cos(ang))
            p.close()
            c.drawPath(p, stroke=0, fill=1)
    c.showPage()
    c.save()


RUNBOOKS = [
    ("RB-101", "Bad release in payments - roll back", "payments",
     "Spike of unhandled exceptions (KeyError, TypeError, NullPointer) in payments shortly after a deploy. "
     "Orders and gateway show HTTP 502 from payments.",
     "Compare the time of the last payments deploy with the first unhandled exception. If errors start "
     "within minutes of a new version, the release is the cause.",
     "Roll back payments to the previous known-good version. Do not restart other services; they recover "
     "on their own once payments is healthy.",
     "rollback payments"),
    ("RB-102", "Inventory database connection pool exhausted", "inventory",
     "Inventory logs 'pool exhausted' or 'could not acquire DB connection'. Browse and checkout fail with 502/503. "
     "Latency on inventory rises to about one second before errors.",
     "Check inventory error messages for pool exhaustion. Usually caused by leaked connections after a long-running query.",
     "Restart the inventory service to release leaked connections. Then raise an incident ticket for the leak.",
     "restart inventory"),
    ("RB-103", "Ledger disk latency (slow fsync)", "ledger",
     "Ledger latency above one second, warnings about slow fsync or slow disk. Ledger itself may show no errors. "
     "Payments times out calling ledger; orders and gateway fail.",
     "Look for slow-fsync warnings and high ledger latency while payments reports timeouts to ledger.",
     "Restart ledger so it fails over to the standby volume. Watch payments timeouts drop to zero.",
     "restart ledger"),
    ("RB-104", "Auth service down / not responding", "auth",
     "Auth stops logging. Gateway reports connection refused to auth. All logins, browse and checkout fail.",
     "Confirm auth has produced no logs recently and callers see connection refused. A crash leaves no shutdown log.",
     "Restart the auth service. Check the crash dump afterwards.",
     "restart auth"),
    ("RB-105", "Payment provider (PSP) outage", "payments",
     "Payments reports timeouts or 503 from the external card provider. No recent deploy.",
     "Check the provider status page. Errors mention the PSP host, not our own code.",
     "Enable the degraded-checkout banner. Do not roll back: our code is not at fault.",
     "notify payments"),
    ("RB-106", "Gateway high error rate (generic)", "gateway",
     "Gateway shows many 5xx responses.",
     "Gateway errors are usually caused by a dependency. Find which downstream service fails first before acting.",
     "Fix the failing dependency. Restart gateway only if gateway itself logs internal errors.",
     "restart gateway"),
]


def make_runbooks(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    styles = getSampleStyleSheet()
    for rid, title, svc, symptoms, diagnosis, remediation, action in RUNBOOKS:
        doc = SimpleDocTemplate(str(folder / f"{rid}.pdf"), pagesize=A4, title=f"{rid} {title}")
        body = [Paragraph(f"Runbook: {rid}", styles["Title"]),
                Paragraph(f"Title: {title}", styles["Heading2"]),
                Paragraph(f"Service: {svc}", styles["Normal"]), Spacer(1, 8)]
        for head, text in (("Symptoms", symptoms), ("Diagnosis", diagnosis), ("Remediation", remediation)):
            body += [Paragraph(f"{head}:", styles["Heading3"]), Paragraph(text, styles["Normal"])]
        body += [Spacer(1, 10), Paragraph(f"ACTION: {action}", styles["Code"])]
        doc.build(body)


def make_images(docs_dir: Path = DOCS_DIR, runbook_id: str = "RB-101", resolution: int = 200):
    """Render architecture.pdf and one runbook PDF to PNG for the OCR path."""
    docs_dir = Path(docs_dir)
    arch_pdf = docs_dir / "architecture.pdf"
    rb_pdf = docs_dir / "runbooks" / f"{runbook_id}.pdf"
    if not arch_pdf.exists() or not rb_pdf.exists():
        make_architecture(arch_pdf)
        make_runbooks(docs_dir / "runbooks")

    out_files = []
    for src in (arch_pdf, rb_pdf):
        dst = src.with_suffix(".png")
        with pdfplumber.open(str(src)) as pdf:
            pdf.pages[0].to_image(resolution=resolution).original.save(dst)
        out_files.append(dst)
    return out_files


def main(argv=None):
    ap = argparse.ArgumentParser(description="Generate RootLens demo PDFs and optional PNG images.")
    ap.add_argument("--images", action="store_true", help="Also render architecture.png and RB-101.png from PDFs")
    ap.add_argument("--runbook", default="RB-101", help="Runbook ID to render as PNG when --images is set")
    args = ap.parse_args(argv)

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    make_architecture(DOCS_DIR / "architecture.pdf")
    make_runbooks(DOCS_DIR / "runbooks")
    print(f"wrote {DOCS_DIR / 'architecture.pdf'} and {len(RUNBOOKS)} runbooks")
    if args.images:
        imgs = make_images(DOCS_DIR, runbook_id=args.runbook)
        print("wrote images:", ", ".join(str(p) for p in imgs))


if __name__ == "__main__":
    main()
