import random
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest
from psycopg.rows import namedtuple_row

from hub import queue
from support import fresh_schema

LEASE = 60
RETRY = {"max_attempts": 3, "base": 0.5, "cap": 600}


@pytest.fixture
def db():
    with fresh_schema() as url:
        yield url


@pytest.fixture
def conn(db):
    with connect(db) as conn:
        yield conn


def connect(db):
    return psycopg.connect(db, autocommit=True)


def add(conn, delivery_id="d1", entity="order:1001", source="shopify"):
    return queue.enqueue(
        conn, source=source, delivery_id=delivery_id, topic="orders/create",
        entity=entity, version=1, payload={"id": 1001},
    )


def row(conn, event_id):
    with conn.cursor(row_factory=namedtuple_row) as cur:
        return cur.execute("select * from events where id = %s", (event_id,)).fetchone()


def expire_lease(conn, event_id):
    conn.execute("update events set lease_until = now() - interval '1 second' where id = %s", (event_id,))


def make_due(conn):
    conn.execute("update events set next_attempt_at = now() where status = 'pending'")


def wait_until_blocked(conn, pid):
    deadline = time.monotonic() + 10
    while not conn.execute("select cardinality(pg_blocking_pids(%s)) > 0", (pid,)).fetchone()[0]:
        assert time.monotonic() < deadline, "the second claim never had to wait"


# Claim


def test_claim_takes_the_event_and_counts_the_try(conn):
    event_id = add(conn)

    event = queue.claim(conn, LEASE)

    assert (event.id, event.entity, event.payload) == (event_id, "order:1001", {"id": 1001})
    assert (event.status, event.attempts, event.claim_no) == ("in_progress", 1, 1)
    seconds_left = conn.execute(
        "select extract(epoch from lease_until - now()) from events where id = %s", (event_id,)
    ).fetchone()[0]
    assert LEASE - 5 < seconds_left <= LEASE
    assert queue.claim(conn, LEASE) is None


def test_event_that_is_not_due_is_not_claimed(conn):
    event_id = add(conn)
    conn.execute("update events set next_attempt_at = now() + interval '1 minute' where id = %s", (event_id,))

    assert queue.claim(conn, LEASE) is None


def test_one_of_two_claims_on_an_entity_wins(db, conn):
    """The second claim starts before the first commits, so only the unique index can stop it."""
    first_id, second_id = add(conn, "d1"), add(conn, "d2")

    with connect(db) as a, connect(db) as b, ThreadPoolExecutor(1) as pool:
        with a.transaction():
            won = queue.claim(a, LEASE)
            other = pool.submit(queue.claim, b, LEASE)
            wait_until_blocked(conn, b.info.backend_pid)
        lost = other.result(timeout=10)

    assert won.id == first_id
    assert lost is None
    waiting = row(conn, second_id)
    assert (waiting.status, waiting.attempts, waiting.claim_no) == ("pending", 0, 0)


def test_many_claims_at_once_take_each_entity_once(db, conn):
    entities = [f"order:{n}" for n in range(1, 4)]
    for entity in entities:
        for n in range(4):
            add(conn, f"{entity}-{n}", entity)
    start = Barrier(8)

    def claim_once(_):
        with connect(db) as mine:
            start.wait(timeout=10)
            return queue.claim(mine, LEASE)

    with ThreadPoolExecutor(8) as pool:
        claimed = [event.entity for event in pool.map(claim_once, range(8)) if event]

    assert sorted(claimed) == entities


def test_entity_is_free_again_once_its_event_is_finished(conn):
    add(conn, "d1")
    second_id = add(conn, "d2")

    queue.finish(conn, queue.claim(conn, LEASE), "applied")

    assert queue.claim(conn, LEASE).id == second_id


# Repeated delivery


def test_repeated_delivery_is_stored_once(conn):
    event_id = add(conn, "d1")

    assert event_id is not None
    assert [add(conn, "d1") for _ in range(4)] == [None] * 4
    assert conn.execute("select count(*) from events").fetchone()[0] == 1


def test_repeated_delivery_does_not_reopen_a_finished_event(conn):
    event_id = add(conn, "d1")
    queue.finish(conn, queue.claim(conn, LEASE), "applied")

    assert add(conn, "d1") is None
    assert row(conn, event_id).status == "applied"


def test_delivery_ids_of_two_sources_do_not_collide(conn):
    assert add(conn, "d1", source="shopify") != add(conn, "d1", source="erp")
    assert conn.execute("select count(*) from events").fetchone()[0] == 2


# Fence

WAYS_TO_END_A_CLAIM = {
    "finish": lambda conn, event: queue.finish(conn, event, "applied"),
    "retry": lambda conn, event: queue.retry(conn, event, "erp_unavailable", "timeout", **RETRY),
    "park": lambda conn, event: queue.park(conn, event, "validation", "bad"),
    "settle": lambda conn, event: queue.settle(conn, event, 5),
}


@pytest.mark.parametrize("end", WAYS_TO_END_A_CLAIM.values(), ids=WAYS_TO_END_A_CLAIM.keys())
def test_worker_that_lost_its_claim_records_nothing(conn, end):
    event_id = add(conn)
    old = queue.claim(conn, LEASE)
    expire_lease(conn, event_id)
    queue.reap(conn, max_attempts=3)
    new = queue.claim(conn, LEASE)
    assert (old.id, old.claim_no, new.claim_no) == (new.id, 1, 2)
    before = row(conn, event_id)

    with pytest.raises(queue.LostClaim):
        with conn.transaction():
            conn.execute("insert into sku_map values ('SKU-001', 9001)")  # what a handler would write
            end(conn, old)

    assert row(conn, event_id) == before
    assert conn.execute("select count(*) from sku_map").fetchone()[0] == 0
    queue.finish(conn, new, "applied")
    assert row(conn, event_id).status == "applied"


def test_fence_holds_after_a_replay(conn):
    """A replay resets attempts, so both claims are attempt 1. Only claim_no tells them apart."""
    event_id = add(conn)
    old = queue.claim(conn, LEASE)
    expire_lease(conn, event_id)
    queue.reap(conn, max_attempts=1)
    queue.replay(conn, "Nishant")
    new = queue.claim(conn, LEASE)
    assert (old.attempts, new.attempts) == (1, 1)

    with pytest.raises(queue.LostClaim):
        queue.finish(conn, old, "applied")

    assert row(conn, event_id).status == "in_progress"


def test_late_finish_is_refused_before_anyone_claims_again(conn):
    event_id = add(conn)
    old = queue.claim(conn, LEASE)
    expire_lease(conn, event_id)
    queue.reap(conn, max_attempts=3)

    with pytest.raises(queue.LostClaim):
        queue.finish(conn, old, "applied")

    assert row(conn, event_id).status == "pending"


# Lease


def test_running_lease_is_left_alone(conn):
    event_id = add(conn)
    queue.claim(conn, LEASE)

    assert queue.reap(conn, max_attempts=3) == 0
    assert row(conn, event_id).status == "in_progress"


def test_expired_lease_returns_the_event_until_the_attempts_are_used_up(conn):
    event_id = add(conn)

    for attempt in (1, 2, 3):
        assert queue.claim(conn, LEASE).attempts == attempt
        expire_lease(conn, event_id)
        assert queue.reap(conn, max_attempts=3) == 1
        after = row(conn, event_id)
        assert after.lease_until is None
        assert after.status == ("pending" if attempt < 3 else "dead")

    assert (after.reason, after.attempts, after.claim_no) == ("crashed", 3, 3)
    assert queue.claim(conn, LEASE) is None


# Backoff


def test_backoff_stays_within_its_bounds():
    for attempt in range(1, 30):
        ceiling = min(600, 0.5 * 2 ** (attempt - 1))
        waits = [queue.backoff(attempt, base=0.5, cap=600) for _ in range(200)]
        assert all(0 <= wait <= ceiling for wait in waits)
        assert max(waits) > ceiling / 2, "the wait has to be spread over the whole range"
        assert min(waits) < ceiling / 2


def test_backoff_doubles_up_to_the_cap(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)

    assert [queue.backoff(n, base=30, cap=3600) for n in range(1, 10)] == [
        30, 60, 120, 240, 480, 960, 1920, 3600, 3600,
    ]


def test_backoff_never_undercuts_the_wait_the_other_side_asked_for(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: high)

    assert queue.backoff(1, base=0.5, cap=600, wait=20) == 20
    assert queue.backoff(1, base=0.5, cap=600, wait=0.1) == 0.5
    assert queue.backoff(1, base=0.5, cap=10, wait=900) == 900, "the cap limits our wait, not theirs"


def test_retry_waits_and_parks_after_the_last_attempt(conn):
    event_id = add(conn)

    for attempt in (1, 2):
        queue.retry(conn, queue.claim(conn, LEASE), "erp_unavailable", "timeout", wait=20, **RETRY)
        after = row(conn, event_id)
        assert (after.status, after.reason, after.last_error) == ("pending", "erp_unavailable", "timeout")
        assert (after.attempts, after.lease_until, after.finished_at) == (attempt, None, None)
        seconds = conn.execute("select extract(epoch from next_attempt_at - now()) from events").fetchone()[0]
        assert 15 < seconds <= 20
        assert queue.claim(conn, LEASE) is None
        make_due(conn)

    queue.retry(conn, queue.claim(conn, LEASE), "erp_unavailable", "timeout", **RETRY)

    after = row(conn, event_id)
    assert (after.status, after.reason, after.attempts) == ("dead", "erp_unavailable", 3)
    assert queue.claim(conn, LEASE) is None


def test_settle_waits_and_gives_the_attempt_back(conn):
    event_id = add(conn)

    queue.settle(conn, queue.claim(conn, LEASE), 5)

    after = row(conn, event_id)
    assert (after.status, after.settled, after.attempts, after.claim_no) == ("pending", True, 0, 1)
    assert queue.claim(conn, LEASE) is None
    make_due(conn)
    assert queue.claim(conn, LEASE).settled is True


# Replay


def dead(conn, delivery_id, entity, reason):
    event_id = add(conn, delivery_id, entity)
    queue.park(conn, queue.claim(conn, LEASE), reason, "it broke")
    return event_id


def test_replay_returns_dead_events_to_the_queue(conn):
    event_id = dead(conn, "d1", "order:1", "erp_unavailable")
    conn.execute("update events set settled = true, notified_at = now()")
    done_id = add(conn, "d2", "order:2")
    queue.finish(conn, queue.claim(conn, LEASE), "applied")
    done = row(conn, done_id)

    assert queue.replay(conn, "Nishant") == 1

    after = row(conn, event_id)
    assert (after.status, after.attempts, after.replays, after.claim_no) == ("pending", 0, 1, 1)
    assert (after.settled, after.notified_at, after.finished_at) == (False, None, None)
    assert row(conn, done_id) == done
    assert conn.execute("select actor, action, detail from audit_log").fetchall() == [
        ("Nishant", "replay", {"events": 1, "reasons": None})
    ]
    assert queue.claim(conn, LEASE).id == event_id
    assert queue.replay(conn, "Nishant") == 0


def test_replay_can_be_limited_to_some_reasons(conn):
    released = dead(conn, "d1", "order:1", "erp_unavailable")
    kept = dead(conn, "d2", "order:2", "unknown_sku")

    assert queue.replay(conn, "Nishant", ["erp_unavailable"]) == 1

    assert row(conn, released).status == "pending"
    assert row(conn, kept).status == "dead"


def test_replay_without_a_name_releases_nothing(conn):
    event_id = dead(conn, "d1", "order:1", "erp_unavailable")

    with pytest.raises(psycopg.errors.CheckViolation):
        queue.replay(conn, "")

    assert row(conn, event_id).status == "dead"


# A request that may still be running on the other side


def test_hold_keeps_the_entity_to_itself(conn):
    add(conn, "d1")
    add(conn, "d2")
    event = queue.claim(conn, LEASE)

    queue.hold(conn, event, 120, "erp_unavailable", "no answer")

    held = conn.execute("""select status, reason, last_error, extract(epoch from lease_until - now())
                             from events where id = %s""", (event.id,)).fetchone()
    assert held[:3] == ("in_progress", "erp_unavailable", "no answer") and 115 < held[3] <= 120
    assert queue.claim(conn, LEASE) is None, "the other event of this order has to wait too"
    assert queue.reap(conn, max_attempts=3) == 0

    expire_lease(conn, event.id)
    assert queue.reap(conn, max_attempts=3) == 1
    assert queue.claim(conn, LEASE).id == event.id, "the held event goes first"


def test_hold_needs_the_claim(conn):
    add(conn)
    event = queue.claim(conn, LEASE)
    expire_lease(conn, event.id)
    queue.reap(conn, max_attempts=3)
    queue.claim(conn, LEASE)
    with pytest.raises(queue.LostClaim):
        queue.hold(conn, event, 120, "erp_unavailable", "no answer")
