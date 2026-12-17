"""Steady synthetic user traffic against the gateway."""
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from rootlens.config import SERVICES


class LoadGenerator:
    def __init__(self, rps: float = 15.0, users: int = 400):
        self.rps, self.users = rps, users
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=32)
        self._client = httpx.Client(timeout=6.0)
        self.sent = 0

    def _one(self):
        user = f"u{random.randint(1, self.users):04d}"
        path = "/checkout" if random.random() < 0.45 else "/browse"
        try:
            self._client.get(f"http://127.0.0.1:{SERVICES['gateway']['port']}{path}",
                             params={"user": user})
        except httpx.HTTPError:
            pass

    def _loop(self):
        interval = 1.0 / self.rps
        while not self._stop.is_set():
            self._pool.submit(self._one)
            self.sent += 1
            time.sleep(interval * random.uniform(0.6, 1.4))

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="loadgen").start()

    def stop(self):
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
