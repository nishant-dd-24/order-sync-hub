"""Claim an event, handle it, and record how it ended."""

import json
import logging
import time

from hub import queue, sync
from hub.errors import Park, Retry, Settle

log = logging.getLogger("hub.worker")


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
        return _retry(conn, event, settings, error.reason, str(error), error.wait)
    except Exception as error:
        log.exception("Event %s failed", event.id)
        return _retry(conn, event, settings, "internal_error", type(error).__name__)


def _retry(conn, event, settings, reason: str, message: str, wait: float = 0) -> str:
    status = queue.retry(
        conn, event, reason, message, wait=wait, max_attempts=settings.max_attempts,
        base=settings.backoff_base_seconds, cap=settings.backoff_cap_seconds)
    return f"{status}/{reason}"
