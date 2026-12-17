"""Starts, stops, restarts and (re)deploys the demo services as local processes.

Works on Windows, macOS and Linux (plain subprocesses, no Docker needed).
"""
import atexit
import ctypes
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path

import httpx

from rootlens.config import LOG_DIR, ROOT, SERVICES, STABLE_VERSIONS, get_start_timeout


class PortInUseError(RuntimeError):
    """Raised when one or more required localhost ports are already in use."""

    def __init__(self, ports: list[int], message: str):
        super().__init__(message)
        self.ports = ports


def is_port_busy(port: int, host: str = "127.0.0.1") -> bool:
    """Return True if a TCP port on host has a listener or an active bind."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        if probe.connect_ex((host, port)) == 0:
            return True

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as binder:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            binder.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            binder.bind((host, port))
        except OSError:
            return True
    return False


def _port_help(ports: list[int], host: str = "127.0.0.1") -> str:
    joined = ", ".join(str(p) for p in ports)
    example = ports[0]
    if sys.platform == "win32":
        return (
            f"Port(s) already in use on {host}: {joined}.\n"
            f"Find the owning process with:  netstat -ano | findstr :{example}\n"
            f"Then inspect or stop it with:  taskkill /F /PID <pid>"
        )
    return (
        f"Port(s) already in use on {host}: {joined}.\n"
        f"Find the owning process with:  lsof -i :{example}\n"
        f"Then stop it with:             kill <pid>"
    )


def check_ports(ports, host: str = "127.0.0.1") -> None:
    """Raise PortInUseError if any port in ports is already busy on host."""
    busy = [p for p in ports if is_port_busy(p, host=host)]
    if busy:
        raise PortInUseError(busy, _port_help(busy, host=host))


class _WinJobObject:
    """Windows Job Object that terminates assigned child trees when closed."""

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    def __init__(self):
        from ctypes import wintypes

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._handle = self._k32.CreateJobObjectW(None, None)
        if not self._handle:
            self._handle = None
            return
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = self._k32.SetInformationJobObject(
            self._handle,
            self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            self.close()

    def assign(self, proc: subprocess.Popen) -> bool:
        if not self._handle:
            return False
        return bool(self._k32.AssignProcessToJobObject(self._handle, int(proc._handle)))

    def close(self):
        if self._handle:
            self._k32.CloseHandle(self._handle)
            self._handle = None


class Orchestrator:
    def __init__(self, log_dir: Path = LOG_DIR):
        self.log_dir = Path(log_dir)
        self.procs: dict[str, subprocess.Popen] = {}
        self.versions = dict(STABLE_VERSIONS)
        self.history: dict[str, list[str]] = {s: [v] for s, v in STABLE_VERSIONS.items()}
        self.lock = threading.RLock()
        self._job = _WinJobObject() if sys.platform == "win32" else None
        ref = weakref.ref(self)
        atexit.register(lambda r=ref: (o := r()) is not None and o.stop_all())

    # -------- process control --------
    def start(self, svc: str, wait: bool = True):
        with self.lock:
            if sys.platform == "win32" and self._job is None:
                self._job = _WinJobObject()
            env = dict(os.environ, RL_SERVICE=svc, RL_VERSION=self.versions[svc],
                       RL_LOG_DIR=str(self.log_dir), PYTHONPATH=str(ROOT))
            cmd = [sys.executable, "-m", "uvicorn", "rootlens.services.app:app",
                   "--host", "127.0.0.1", "--port", str(SERVICES[svc]["port"]),
                   "--log-level", "warning", "--no-access-log"]
            kwargs: dict = {
                "env": env,
                "cwd": str(ROOT),
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(cmd, **kwargs)
            if self._job is not None:
                self._job.assign(proc)
            self.procs[svc] = proc
        if wait:
            if not self.wait_healthy(svc):
                raise RuntimeError(f"{svc} did not become healthy")

    def wait_healthy(self, svc: str, timeout: float | None = None) -> bool:
        if timeout is None:
            timeout = get_start_timeout()
        port = SERVICES[svc]["port"]
        end = time.time() + timeout
        while time.time() < end:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        return False

    def stop(self, svc: str):
        with self.lock:
            p = self.procs.pop(svc, None)
        if p and p.poll() is None:
            if sys.platform == "win32" and hasattr(signal, "CTRL_BREAK_EVENT"):
                try:
                    p.send_signal(signal.CTRL_BREAK_EVENT)
                    p.wait(timeout=3)
                    return
                except (OSError, subprocess.TimeoutExpired):
                    pass
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()

    def kill(self, svc: str):
        """Simulate a crash: no graceful shutdown, no log line."""
        with self.lock:
            p = self.procs.get(svc)
        if p and p.poll() is None:
            p.kill()
            p.wait(timeout=5)

    def restart(self, svc: str):
        self.stop(svc)
        self.start(svc)

    def deploy(self, svc: str, version: str):
        with self.lock:
            self.versions[svc] = version
            self.history[svc].append(version)
        self.restart(svc)

    def rollback(self, svc: str, version: str):
        self.deploy(svc, version)

    def is_running(self, svc: str) -> bool:
        p = self.procs.get(svc)
        return bool(p and p.poll() is None)

    def start_all(self):
        check_ports([SERVICES[s]["port"] for s in SERVICES])
        self.log_dir.mkdir(parents=True, exist_ok=True)
        try:
            for svc in SERVICES:
                self.start(svc, wait=False)
            for svc in SERVICES:
                if not self.wait_healthy(svc):
                    raise RuntimeError(f"{svc} did not become healthy")
        except Exception:
            self.stop_all()
            raise

    def stop_all(self):
        with self.lock:
            names = list(self.procs)
        for svc in names:
            self.stop(svc)
        with self.lock:
            if self._job is not None:
                self._job.close()
                self._job = None

    def status(self) -> dict:
        return {s: {"running": self.is_running(s), "version": self.versions[s],
                    "port": SERVICES[s]["port"]} for s in SERVICES}
