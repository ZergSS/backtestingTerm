"""Cross-platform Compose runtime: trusted broker and package builder."""
import logging
import os
from pathlib import Path
import signal
from threading import Event,Thread

from app.strategies.isolated.broker import serve
from app.strategies.isolated.environment_manager import serve_manager

log=logging.getLogger(__name__)


def main():
    logging.basicConfig(level=logging.INFO)
    directory=Path(os.environ.get("STRATEGY_STATE_DIR","/run/strategy-broker"))
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    directory.chmod(0o700)
    stopping,ready=Event(),Event()
    failed=[]
    def broker():
        try:
            serve(directory/"runner.sock",stopping=stopping,ready=ready)
        except Exception:
            failed.append(True)
            log.exception("Strategy broker failed")
            stopping.set()
    for sig in (signal.SIGTERM,signal.SIGINT):
        signal.signal(sig,lambda *_:stopping.set())
    worker=Thread(target=broker,name="strategy-broker",daemon=True)
    worker.start()
    try:
        while not ready.wait(.2) and not stopping.is_set():
            pass
        if ready.is_set() and not stopping.is_set():
            serve_manager(directory/"manager.sock",stopping)
    finally:
        stopping.set()
        worker.join(timeout=45)
        if worker.is_alive():
            raise RuntimeError("Strategy broker did not stop; inspect sandbox containers")
    if failed:
        raise RuntimeError("Strategy broker failed")


if __name__=="__main__":
    main()
