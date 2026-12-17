"""Breaks the system repeatedly and measures diagnosis accuracy and speed.

    python scripts/evaluate.py --reps 3

Each run: inject a scenario -> wait for a diagnosis -> approve the suggested fix
(as an engineer would) -> wait for recovery. Writes results/evaluation.md.
"""
import argparse
import platform
import random
import statistics
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rootlens.platform.scenarios import SCENARIOS  # noqa: E402
from rootlens.runtime import Runtime  # noqa: E402


def main():
    import os
    os.environ["RL_AI_DISABLED"] = "1"
    os.environ["GEMINI_API_KEY"] = ""
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    runs = [s for s in SCENARIOS for _ in range(args.reps)]
    random.Random(args.seed).shuffle(runs)

    with tempfile.TemporaryDirectory() as tmp:
        rt = Runtime(db_path=Path(tmp) / "evaluate.db")
        rt.start()
        print("warming up 20 s ...")
        time.sleep(20)
        rows = []
        try:
            for n, sc in enumerate(runs, 1):
                while rt.engine.incident is not None or time.time() < rt.engine.cooldown_until:
                    time.sleep(0.5)
                time.sleep(4)
                done_before = len(rt.engine.resolved)
                rt.break_system(sc)
                t0 = time.time()
                while rt.engine.incident is None and time.time() - t0 < 30:
                    time.sleep(0.1)
                inc = rt.engine.incident
                if inc is None:
                    rows.append({"run": n, "scenario": sc, "root": "-", "correct": False, "ttd": None, "ttr": None,
                                 "fix": "-"})
                    print(f"{n:2d} {sc:22s} NOT DIAGNOSED in 30 s")
                    continue
                time.sleep(1.0)          # engineer reads the plan
                plan = rt.engine.incident.plan
                rt.executor.approve(plan["id"], approver="evaluate.py")
                while len(rt.engine.resolved) == done_before and time.time() - t0 < 90:
                    time.sleep(0.2)
                st = rt.state()
                r = st["resolved"][-1] if len(rt.engine.resolved) > done_before else (st["incident"] or {})
                row = {"run": n, "scenario": sc, "root": r.get("root"), "correct": r.get("correct", False),
                       "ttd": r.get("time_to_diagnosis_s"), "ttr": r.get("time_to_recovery_s"),
                       "fix": (r.get("plan") or {}).get("command", "-")}
                rows.append(row)
                print(f"{n:2d} {sc:22s} root={row['root']:10s} correct={row['correct']} "
                      f"diagnosis={row['ttd']}s fix={row['fix']} recovery={row['ttr']}s")
        finally:
            rt.stop()

    ttd = [r["ttd"] for r in rows if r["ttd"] is not None and r["correct"]]
    ttr = [r["ttr"] for r in rows if r["ttr"] is not None]
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    lines = [f"# RootLens evaluation - {datetime.now():%Y-%m-%d %H:%M}", "",
             f"Machine: {platform.platform()}, Python {platform.python_version()}, "
             f"{platform.processor() or platform.machine()}", "",
             f"Runs: {len(rows)} ({args.reps} per scenario, shuffled, seed {args.seed}). "
             f"Load: ~15 requests/s across 6 services.", "",
             f"**Correct root cause: {sum(r['correct'] for r in rows)}/{len(rows)}**", ""]
    if ttd:
        lines.append(f"Failure -> diagnosis: median {statistics.median(ttd):.2f} s, max {max(ttd):.2f} s")
    if ttr:
        lines.append(f"Fix approved -> recovered: median {statistics.median(ttr):.2f} s, max {max(ttr):.2f} s")
    lines += ["", "| Run | Scenario | Diagnosed root | Correct | Failure -> diagnosis (s) | Fix | Fix -> recovered (s) |",
              "|---|---|---|---|---|---|---|"]
    lines += [f"| {r['run']} | {r['scenario']} | {r['root']} | {'yes' if r['correct'] else 'NO'} | {r['ttd']} | "
              f"`{r['fix']}` | {r['ttr']} |" for r in rows]
    (out / "evaluation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:8]))
    print(f"wrote {out / 'evaluation.md'}")


if __name__ == "__main__":
    main()
