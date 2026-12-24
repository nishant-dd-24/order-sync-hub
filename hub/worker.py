"""Claim an event, handle it, and record how it ended."""

import json
import logging
import time
from threading import Event, Thread

import httpx
import psycopg

from hub import connect, housekeeping, queue, sync
from hub.errors import Park, Retry, Settle

log = logging.getLogger("hub.worker")


def run(settings, stop: Event, http: httpx.Client | None = None) -> None:
    """The worker process: some threads that handle events, one that keeps house. Ends when told to stop."""
    http = http or httpx.Client()
    shopify, erp = connect.clients(settings, http)
    threads = [Thread(target=_work, args=(settings, shopify, erp, stop)) for _ in range(settings.worker_threads)]
    threads.append(Thread(target=housekeeping.run, args=(settings, shopify, erp, http, stop)))
    for thread in threads:
        thread.start()
    stop.wait()
    for thread in threads:
        thread.join()


def _work(settings, shopify, erp, stop: Event) -> None:
    while not stop.is_set():
        try:
            with psycopg.connect(settings.database_url, autocommit=True) as conn:
                while not stop.is_set():
                    if not step(conn, shopify, erp, settings):
                        stop.wait(0.2)
        except Exception as error:  # Most likely the database went away. The event's lease covers it.
            log.warning("A worker thread starts over: %s", type(error).__name__)
            stop.wait(1)


def step(conn, shopify, erp, settings) -> bool:
    """Handle one event. Return False if none is due."""
    event = queue.claim(conn, settings.lease_seconds)
    if event is None:
        return False
    started = time.monotonic()
    try:
        outcome = _run(conn, event, shopify, erp, settings)
    except queue.LostClaim:
        outcome = "lost_claim"
    log.info(json.dumps({
        "id": event.id, "entity": event.entity, "source": event.source, "attempt": event.attempts,
        "outcome": outcome, "ms": round((time.monotonic() - started) * 1000)}))
    return True


def _run(conn, event, shopify, erp, settings) -> str:
    try:
        return sync.handle(conn, event, shopify, erp, settings)
    except queue.LostClaim:
        raise
    except Settle:
        queue.settle(conn, event, settings.settle_seconds)
        return "settle"
    except Park as error:
        queue.park(conn, event, error.reason, str(error))
        return f"dead/{error.reason}"
    except Retry as error:
        housekeeping.mark_down(conn, error)
        if error.hold:
            queue.hold(conn, event, error.hold, error.reason, str(error))
            return f"held/{error.reason}"
        return _retry(conn, event, settings, error.reason, str(error), error.wait)
    except Exception as error:
        log.exception("Event %s failed", event.id)
        return _retry(conn, event, settings, "internal_error", type(error).__name__)


def _retry(conn, event, settings, reason: str, message: str, wait: float = 0) -> str:
    status = queue.retry(
        conn, event, reason, message, wait=wait, max_attempts=settings.max_attempts,
        base=settings.backoff_base_seconds, cap=settings.backoff_cap_seconds)
    return f"{status}/{reason}"
