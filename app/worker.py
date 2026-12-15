"""Background worker: takes queued messages and runs the agents on them (ported from the desk).

- WORKER_CONCURRENCY messages run in parallel (default 2).
- While the kill switch is ON nothing new starts (running messages are stopped by the guard hook).
- Messages stuck in 'processing' longer than STALE_MINUTES go back to the queue.
- The follow-up job (no LLM) turns scheduled touches that are due by CRM_CLOCK into send_email
  proposals for a human to approve. It runs once a minute and never sends anything itself.

Run: python -m app.worker            (forever)
     python -m app.worker --drain    (exit when the queue is empty)
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from app.agents.runner import run_message
from app.db import init_schema
from app.tools import crm

log = logging.getLogger("worker")

CONCURRENCY = int(os.environ.get("WORKER_CONCURRENCY", "2"))
POLL_SECONDS = float(os.environ.get("WORKER_POLL_SECONDS", "2"))
STALE_MINUTES = int(os.environ.get("STALE_MINUTES", "10"))
JANITOR_SECONDS = 60


async def _slot(n: int, stop: asyncio.Event, drain: bool = False) -> None:
    while not stop.is_set():
        try:
            if await asyncio.to_thread(crm.kill_switch_on):
                if drain:
                    return
                await asyncio.sleep(POLL_SECONDS)
                continue
            message_id = await asyncio.to_thread(crm.claim_next_message)
            if message_id is None:
                if drain:
                    return
                await asyncio.sleep(POLL_SECONDS)
                continue
            log.info("slot %d: message %s started", n, message_id)
            out = await run_message(message_id)
            if out.status == "processing":   # preflight refused (kill switch flipped after the claim)
                await asyncio.to_thread(crm.unclaim, message_id)
            log.info("slot %d: message %s -> %s/%s ($%.4f, %.1fs)", n, message_id, out.status, out.outcome,
                     out.cost_usd, out.duration_ms / 1000)
        except Exception:  # noqa: BLE001 - keep the worker alive
            log.exception("slot %d: unexpected error", n)
            await asyncio.sleep(POLL_SECONDS)


def janitor_tick() -> tuple[list[int], list[int]]:
    stale = crm.requeue_stale(STALE_MINUTES)
    proposed = crm.propose_due_followups()
    return stale, proposed


async def _janitor(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            stale, proposed = await asyncio.to_thread(janitor_tick)
            if stale:
                log.warning("requeued stale messages: %s", stale)
            if proposed:
                log.info("due follow-ups proposed for approval: %s", proposed)
        except Exception:  # noqa: BLE001
            log.exception("janitor error")
        try:
            await asyncio.wait_for(stop.wait(), JANITOR_SECONDS)
        except TimeoutError:
            pass


async def main(drain: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await asyncio.to_thread(init_schema)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker started: concurrency=%d, stale after %d min", CONCURRENCY, STALE_MINUTES)
    if drain:
        await asyncio.gather(*(_slot(i + 1, stop, drain=True) for i in range(CONCURRENCY)))
        log.info("queue drained")
        return
    await asyncio.gather(_janitor(stop), *(_slot(i + 1, stop) for i in range(CONCURRENCY)))


if __name__ == "__main__":
    asyncio.run(main(drain="--drain" in sys.argv))
