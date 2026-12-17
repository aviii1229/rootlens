"""Single verification command: byte-compile, unit tests, and 60s smoke run."""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rootlens.platform.scenarios import SCENARIOS  # noqa: E402
from rootlens.runtime import Runtime  # noqa: E402


def _run_step(name: str, cmd: list[str]) -> None:
    print(f"==> {name}: {' '.join(cmd)}", flush=True)
    res = subprocess.run(cmd, cwd=ROOT)
    if res.returncode != 0:
        raise RuntimeError(f"{name} failed with exit code {res.returncode}")


def _smoke_run(timeout_s: float = 60.0, scenario: str = "inventory-db-pool") -> None:
    print(f"==> smoke run ({scenario}, max {timeout_s:.0f}s)", flush=True)
    deadline = time.monotonic() + timeout_s
    expected_root = SCENARIOS[scenario]["expected_root"]
    with tempfile.TemporaryDirectory() as tmp:
        rt = Runtime(db_path=Path(tmp) / "check.db")
        rt.start()
        try:
            while time.monotonic() < deadline:
                if not rt.state()["warming_up"]:
                    break
                time.sleep(0.5)
            else:
                raise TimeoutError("Timed out waiting for warm-up")

            rt.break_system(scenario)
            while time.monotonic() < deadline:
                inc = rt.engine.incident
                if inc is not None:
                    if inc.root != expected_root:
                        raise AssertionError(f"Expected root {expected_root!r}, got {inc.root!r}")
                    print(f"    smoke ok: diagnosed {inc.root!r} for {scenario}", flush=True)
                    return
                time.sleep(0.2)
            raise TimeoutError(f"Timed out waiting for diagnosis of {scenario}")
        finally:
            rt.stop()


def main() -> int:
    import os
    os.environ["RL_AI_DISABLED"] = "1"
    os.environ["GEMINI_API_KEY"] = ""
    try:
        _run_step("compileall", [sys.executable, "-m", "compileall", "-q", "rootlens", "scripts", "tests"])
        _run_step("pytest", [sys.executable, "-m", "pytest", "-q"])
        _smoke_run()
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr, flush=True)
        return 1
    print("ALL CHECKS PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
