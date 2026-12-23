"""Work that no event asks for. One process does it, once a second."""

import logging
import time

import httpx
import psycopg

from hub import errors, load, queue

log = logging.getLogger("hub.housekeeping")


class TickFailed(Exception):
    """Some jobs of a round failed. The others were done."""


def run(settings, shopify, erp, http: httpx.Client, stop) -> None:
    """Keep house until told to stop. Waits while another process does it."""
    while not stop.is_set():
        try:
            with psycopg.connect(settings.database_url, autocommit=True) as conn:
                while not take_turn(conn):
                    if stop.wait(5):
                        return
                _keep(conn, shopify, erp, http, settings, stop)
        except psycopg.Error as error:
            log.warning("Housekeeping lost its database connection: %s", type(error).__name__)
            stop.wait(1)


def take_turn(conn) -> bool:
    """The lock is held for as long as this connection lives."""
    return conn.execute(
        "select pg_try_advisory_lock(hashtext('order-sync-hub housekeeping ' || current_schema()))").fetchone()[0]


def _keep(conn, shopify, erp, http, settings, stop) -> None:
    last_failure, next_cleaning = None, 0.0
    while not stop.wait(1):
        try:
            tick(conn, shopify, erp, http, settings)
            failure = None
        except TickFailed as error:
            failure = str(error)
        if failure != last_failure:  # Not once a second while an outage lasts.
            log.warning("Housekeeping: %s", failure or "all jobs work again")
            last_failure = failure
        if time.monotonic() >= next_cleaning:
            empty_payloads(conn, settings)
            next_cleaning = time.monotonic() + 3600


def tick(conn, shopify, erp, http: httpx.Client, settings) -> None:
    """One round. A job that fails does not stop the others."""
    failures = []
    for name, job in {
        "reap": lambda: queue.reap(conn, max_attempts=settings.max_attempts),
        "probe": lambda: probe(conn, {"shopify": shopify, "erp": erp}),
        "count_orders": lambda: count_orders(conn, shopify, settings),
        "alert": lambda: alert(conn, http, settings),
    }.items():
        try:
            job()
        except psycopg.Error:
            raise
        except Exception as error:
            if isinstance(error, errors.Retry):
                mark_down(conn, error)
            failures.append(f"{name}: {type(error).__name__} {error}")
    if failures:
        raise TickFailed("; ".join(failures))


# Which side is up


def mark_down(conn, error: errors.Retry) -> None:
    """Remember that a side did not answer. Nothing is written if that is known already."""
    side = error.reason.removesuffix("_unavailable")
    if side != error.reason:
        _mark(conn, side, False, str(error))


def _mark(conn, side: str, ok: bool, error: str | None) -> None:
    conn.execute(
        """insert into endpoints (name, ok, last_error) values (%s, %s, %s)
           on conflict (name) do update set ok = excluded.ok, since = now(), last_error = excluded.last_error
            where endpoints.ok <> excluded.ok""", (side, ok, error))


def probe(conn, clients: dict) -> None:
    """Ask a side that is marked down whether it is back."""
    for (side,) in conn.execute("select name from endpoints where not ok").fetchall():
        try:
            clients[side].ping()
        except errors.Retry as error:
            if error.reason.endswith("_unavailable"):
                continue
        except errors.Park:
            pass  # It refused the call, so it does answer.
        _mark(conn, side, True, None)


# Lost orders


def count_orders(conn, shopify, settings) -> None:
    """Compare Shopify's order count with the orders the hub knows.

    The comparison waits five seconds after the count, so that an order whose webhook is under way
    is not reported as lost.
    """
    reading = conn.execute(
        "select shopify, counted_at, counted_at <= now() - interval '5 seconds' from order_count_reading").fetchone()
    if reading is None:
        recent = conn.execute("select 1 from order_count where counted_at > now() - make_interval(secs => %s)",
                              (settings.count_interval_seconds,)).fetchone()
        if not recent:
            count = shopify.count_orders(load.created_between(settings.orders_since))
            conn.execute("insert into order_count_reading (shopify, counted_at) values (%s, now()) on conflict do nothing",
                         (count,))
        return
    count, counted_at, ripe = reading
    if ripe:
        with conn.transaction():
            conn.execute(
                """insert into order_count (shopify, counted_at, missing)
                   select %(count)s, %(at)s, greatest(%(count)s - count(*), 0) from (
                     select order_id::text from order_state
                      union
                     select coalesce(order_id::text, entity) from events
                      where (order_id is not null or entity like 'unreadable:%%')
                        and status in ('pending','in_progress','dead')) known
                   on conflict (only_row) do update
                      set shopify = excluded.shopify, counted_at = excluded.counted_at, missing = excluded.missing""",
                {"count": count, "at": counted_at})
            conn.execute("delete from order_count_reading")


# Alerts


def alert(conn, http: httpx.Client, settings) -> None:
    """Tell n8n about new dead letters, once for all of them: when no more arrive, or after a minute."""
    if not settings.n8n_alert_url:
        return
    batch = conn.execute(
        """select array_agg(id), max(finished_at) from events where status = 'dead' and notified_at is null
           having max(finished_at) < now() - make_interval(secs => %s)
               or min(finished_at) < now() - interval '1 minute'""", (settings.alert_quiet_seconds,)).fetchone()
    if batch is None:
        return
    http.post(settings.n8n_alert_url, headers={"Authorization": f"Bearer {settings.hub_token}"},
              json={}, timeout=5).raise_for_status()
    # An event that was replayed and parked again in the meantime is news once more.
    conn.execute("update events set notified_at = now() where id = any(%s) and status = 'dead' and finished_at <= %s",
                 batch)


# Retention


def empty_payloads(conn, settings) -> None:
    """Forget the customer data of finished work. Dead letters keep theirs, a replay needs it."""
    age = (settings.payload_days,)
    conn.execute("""update events set payload = '{}' where status in ('applied','skipped') and payload <> '{}'
                       and finished_at < now() - make_interval(days => %s)""", age)
    conn.execute("""update drift_items i set payload = null, shopify_value = null, erp_value = null
                      from drift_runs r where r.id = i.run_id and i.payload is not null
                       and r.started_at < now() - make_interval(days => %s)""", age)
