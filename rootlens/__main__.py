import atexit
import os
import signal
import sys
import threading
import webbrowser

import uvicorn

from rootlens import server
from rootlens.config import DASHBOARD_PORT, SERVICES, load_dotenv
from rootlens.platform.orchestrator import PortInUseError, check_ports


def _shutdown():
    if server.rt is not None:
        server.rt.stop()


def main():
    load_dotenv()
    host = os.environ.get("RL_HOST", "").strip() or "127.0.0.1"
    no_browser = os.environ.get("RL_NO_BROWSER", "").strip().lower() in ("1", "true", "yes")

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
    timer = None
    if not no_browser:
        timer = threading.Timer(4.0, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    try:
        uvicorn.run(
            "rootlens.server:app",
            host=host,
            port=DASHBOARD_PORT,
            log_level="warning",
            timeout_graceful_shutdown=2,
        )
    except KeyboardInterrupt:
        pass
    finally:
        if timer is not None:
            timer.cancel()
        _shutdown()


if __name__ == "__main__":
    main()
