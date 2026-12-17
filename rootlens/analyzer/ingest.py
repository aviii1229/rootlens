"""Tails every <service>.log in a folder at the same time (one thread per stream)."""
import json
import threading
import time
from pathlib import Path


class LogIngestor:
    def __init__(self, log_dir: Path, sink, poll: float = 0.05):
        self.log_dir, self.sink, self.poll = Path(log_dir), sink, poll
        self._threads: dict[str, threading.Thread] = {}
        self._stop = threading.Event()
        self.lines = 0
        self.bad_lines = 0

    def _tail(self, path: Path):
        with open(path, "r", encoding="utf-8") as f:
            buf = ""
            while not self._stop.is_set():
                chunk = f.readline()
                if not chunk:
                    time.sleep(self.poll)
                    continue
                buf += chunk
                if not buf.endswith("\n"):
                    continue  # partial line, wait for the rest
                line, buf = buf.strip(), ""
                if not line:
                    continue
                try:
                    self.sink(json.loads(line))
                    self.lines += 1
                except (json.JSONDecodeError, KeyError, TypeError):
                    self.bad_lines += 1

    def _discover(self):
        while not self._stop.is_set():
            for p in self.log_dir.glob("*.log"):
                if p.name not in self._threads:
                    t = threading.Thread(target=self._tail, args=(p,), daemon=True,
                                         name=f"tail-{p.stem}")
                    self._threads[p.name] = t
                    t.start()
            time.sleep(0.5)

    def start(self):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._discover, daemon=True, name="log-discovery").start()

    def stop(self):
        self._stop.set()

    @property
    def streams(self):
        return sorted(n.removesuffix(".log") for n in self._threads)
