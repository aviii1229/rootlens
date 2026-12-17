import atexit
import signal
import sys
import threading
import webbrowser

import uvicorn

from rootlens import server
from rootlens.config import DASHBOARD_PORT, SERVICES
from rootlens.platform.orchestrator import PortInUseError, check_ports


def _shutdown():
    if server.rt is not None:
        server.rt.stop()


def main():
    ports = [DASHBOARD_PORT, *(v["port"] for v in SERVICES.values())]
    try:
        check_ports(ports)
    except PortInUseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    atexit.register(_shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, lambda _s, _f: (_shutdown(), sys.exit(0)))

    url = f"http://127.0.0.1:{DASHBOARD_PORT}"
    print(f"RootLens starting - open {url}  (Ctrl+C to stop)")
    timer = threading.Timer(4.0, lambda: webbrowser.open(url))
    timer.daemon = True
    timer.start()
    try:
        uvicorn.run(
            "rootlens.server:app",
            host="127.0.0.1",
            port=DASHBOARD_PORT,
            log_level="warning",
            timeout_graceful_shutdown=2,
        )
    except KeyboardInterrupt:
        pass
    finally:
        timer.cancel()
        _shutdown()


if __name__ == "__main__":
    main()
