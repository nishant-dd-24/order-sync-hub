"""The queue in the events table.

finish, retry, park and settle end a claim. Call them in the transaction that holds the
handler's own writes, and let LostClaim roll that transaction back.
"""

import random

import psycopg
from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

CLAIM = """
with next as (
  select e.id from events e
   where e.status = 'pending' and e.next_attempt_at <= now()
     and not exists (select 1 from events b where b.entity = e.entity and b.status = 'in_progress')
   order by e.next_attempt_at, e.id
   limit 1
   for update skip locked)
update events e
   set status = 'in_progress', attempts = e.attempts + 1, claim_no = e.claim_no + 1,
       lease_until = now() + make_interval(secs => %s)
  from next where e.id = next.id
returning e.*
"""


class LostClaim(Exception):
    """The lease ran out and the event is no longer this worker's."""


def enqueue(conn, *, source, delivery_id, topic, entity, version, payload,
            status="pending", reason=None, error=None) -> int | None:
    """Store an event. Return its id, or None if this delivery is already here."""
    row = conn.execute(
        """insert into events (source, delivery_id, topic, entity, version, payload,
                               status, reason, last_error, finished_at)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, case when %s then now() end)
           on conflict (source, delivery_id) do nothing
           returning id""",
        (source, delivery_id, topic, entity, version, Jsonb(payload),
         status, reason, error, status != "pending"),
    ).fetchone()
    return row[0] if row else None


def claim(conn, lease_seconds):
    """Take one due event whose entity has nothing in progress. Return its row, or None."""
    while True:
        try:
            with conn.transaction(), conn.cursor(row_factory=namedtuple_row) as cur:
                return cur.execute(CLAIM, (lease_seconds,)).fetchone()
        except psycopg.errors.UniqueViolation:
            pass  # Another worker took an event of the same entity at the same moment.


def finish(conn, event, status, reason=None) -> None:
    """End a claim as applied or skipped."""
    _end_claim(
        conn, event, "status = %(status)s, reason = %(reason)s, finished_at = now()",
        status=status, reason=reason,
    )


def park(conn, event, reason, error) -> None:
    """End a claim as dead. The event then waits for a person."""
    _end_claim(
        conn, event, "status = 'dead', reason = %(reason)s, last_error = %(error)s, finished_at = now()",
        reason=reason, error=error,
    )


def retry(conn, event, reason, error, *, max_attempts, base, cap, wait=0) -> str:
    """Try again later, or park the event if this was its last attempt. Return its new status."""
    if event.attempts >= max_attempts:
        park(conn, event, reason, error)
        return "dead"
    _end_claim(
        conn, event,
        """status = 'pending', reason = %(reason)s, last_error = %(error)s,
           next_attempt_at = now() + make_interval(secs => %(delay)s)""",
        reason=reason, error=error, delay=backoff(event.attempts, base, cap, wait),
    )
    return "pending"


def settle(conn, event, seconds) -> None:
    """Wait for a webhook that may explain what the handler saw. This does not cost an attempt."""
    _end_claim(
        conn, event,
        """status = 'pending', settled = true, attempts = attempts - 1,
           next_attempt_at = now() + make_interval(secs => %(seconds)s)""",
        seconds=seconds,
    )


def hold(conn, event, seconds, reason, error) -> None:
    """Keep the claim, and with it the entity, although nobody works on it. reap ends it when the time is up."""
    held = conn.execute(
        """update events set lease_until = now() + make_interval(secs => %s), reason = %s, last_error = %s
            where id = %s and claim_no = %s and status = 'in_progress'""",
        (seconds, reason, error, event.id, event.claim_no))
    if held.rowcount == 0:
        raise LostClaim(f"event {event.id}, claim {event.claim_no}")


def _end_claim(conn, event, changes, **values) -> None:
    ended = conn.execute(
        f"""update events set lease_until = null, {changes}
             where id = %(id)s and claim_no = %(claim_no)s and status = 'in_progress'""",
        {**values, "id": event.id, "claim_no": event.claim_no},
    )
    if ended.rowcount == 0:
        raise LostClaim(f"event {event.id}, claim {event.claim_no}")


def backoff(attempt, base, cap, wait=0) -> float:
    """Seconds until the next try: random, and never less than the other side asked for."""
    return max(random.uniform(0, min(cap, base * 2 ** (attempt - 1))), wait)


def reap(conn, *, max_attempts) -> int:
    """Take events back from workers whose lease has expired. Return how many."""
    return conn.execute(
        """update events
              set lease_until = null,
                  last_error = 'The worker stopped before it finished.',
                  status = case when attempts < %(max)s then 'pending' else 'dead' end,
                  reason = case when attempts < %(max)s then reason else 'crashed' end,
                  finished_at = case when attempts < %(max)s then null else now() end
            where id in (select id from events
                          where status = 'in_progress' and lease_until < now()
                            for update skip locked)""",  # locked: its worker is finishing it right now
        {"max": max_attempts},
    ).rowcount


def replay(conn, by, reasons=None, alert_id=None) -> int:
    """Release dead events, all of them or those with one of these reasons. Return how many.

    Closes the alert that was answered, and any other once nothing is dead any more.
    """
    with conn.transaction():
        released = conn.execute(
            """update events
                  set status = 'pending', attempts = 0, settled = false, notified_at = null,
                      replays = replays + 1, next_attempt_at = now(), finished_at = null
                where status = 'dead' and (%(reasons)s::text[] is null or reason = any(%(reasons)s))""",
            {"reasons": reasons},
        ).rowcount
        conn.execute(
            "insert into audit_log (actor, action, detail) values (%s, 'replay', %s)",
            (by, Jsonb({"events": released, "reasons": reasons})),
        )
        conn.execute(
            """update alerts set status = 'closed', closed_at = now(), closed_by = %s
                where status = 'open' and (id = %s or
                      kind = 'dead_letters' and not exists (select 1 from events where status = 'dead'))""",
            (by, alert_id),
        )
    return released
