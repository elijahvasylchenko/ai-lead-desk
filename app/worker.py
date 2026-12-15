"""Worker placeholder for M0. It only keeps the compose service up and processes nothing.

M1/M2 replace this with the desk's worker: FOR UPDATE SKIP LOCKED queue, concurrency, stale
requeue, --drain, and the due-follow-up job.
"""

from __future__ import annotations

import signal
import time


def main() -> None:
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print("worker: M0 placeholder, no agent runner yet; idling", flush=True)
    while not stop:
        time.sleep(1)


if __name__ == "__main__":
    main()
