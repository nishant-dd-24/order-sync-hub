import json
import logging
from collections import Counter
from decimal import Decimal
from pathlib import Path
from random import Random
from threading import Lock
from time import sleep

import httpx
import pytest
from pydantic import ValidationError

from hub import errors, orders, queue
from hub.config import Settings
from support import Killed, World, fresh_schema


@pytest.fixture
def new_world():
    """Makes a world whose SKUs are paired. Keyword arguments are settings."""
    worlds = []
    with fresh_schema() as url:
        def make(**settings):
            worlds.append(World(url, **settings))
            worlds[-1].pair()
            return worlds[-1]
        yield make
        for world in worlds:
            world.close()


@pytest.fixture
def world(new_world):
    return new_world()


# 1
def test_duplicate_webhook_creates_one_order(world):
    world.http.post("http://shop/_mock/faults", json={"duplicate": 5})
    order = world.shopify.place_order({"SKU-001": 2})

    world.settle()

    assert world.outcomes("order:%") == [("applied", None)]
    assert list(world.erp_orders()) == [order]
    assert world.erp.state()["writes"] == 1
    world.assert_stock_is_equal()


# 2
def test_stale_update_is_dropped(world):
    order = world.shopify.place_order({"SKU-001": 1})
    world.settle()
    world.shopify.edit_order(order, {"SKU-001": 2})
    world.shopify.edit_order(order, {"SKU-001": 3})
    second, third = world.webhooks("orders/updated")

    world.send([third])
    world.work()
    world.send([second])
    world.settle()

    assert world.erp_units(order) == {"SKU-001": 3}
    assert world.outcomes("order:%") == [("applied", None), ("applied", None), ("skipped", "stale")]
    assert world.erp.state()["writes"] == 2
    world.assert_stock_is_equal()


def test_late_update_is_dropped_after_the_order_was_changed_back(world):
    """The newest version equals what the ERP has, so nothing is written. The version still has to count."""
    order = world.shopify.place_order({"SKU-001": 1})
    world.settle()
    world.shopify.edit_order(order, {"SKU-001": 2})
    world.shopify.edit_order(order, {"SKU-001": 1})
    changed, changed_back = world.webhooks("orders/updated")

    world.send([changed_back])
    world.work()
    world.send([changed])
    world.settle()

    assert world.outcomes("order:%")[1:] == [("skipped", "in_sync"), ("skipped", "stale")]
    assert world.erp_units(order) == {"SKU-001": 1}
    world.assert_stock_is_equal()


# 4
def test_stock_conflict_follows_owner(world):
    world.erp.set_stock("SKU-007", 42)
    world.settle()
    assert world.shopify_shows("SKU-007") == 42

    world.shopify.set_stock("SKU-007", 999)
    world.settle()

    assert (world.shopify_shows("SKU-007"), world.erp.state()["stock"]["SKU-007"]) == (42, 42)
    [conflict] = world.conflicts()
    assert (conflict.entity, conflict.field, conflict.owner) == ("stock:SKU-007", "available", "erp")
    assert (conflict.owner_value, conflict.other_value) == ("42", "999")
    assert ("applied", "conflict") in world.outcomes("stock:SKU-007")
    assert world.open_events() == 0


def test_older_stock_webhook_is_stale(world):
    world.erp.set_stock("SKU-007", 42)
    world.settle()
    world.shopify.set_stock("SKU-007", 40)
    world.shopify.set_stock("SKU-007", 42)
    older, newer = world.webhooks("inventory_levels/")

    world.send([newer])
    world.work()
    world.send([older])
    world.settle()

    assert world.outcomes("stock:SKU-007")[-2:] == [("skipped", "echo"), ("skipped", "stale")]
    assert world.conflicts() == []


# 5
def test_own_write_does_not_echo(world):
    world.erp.set_stock("SKU-009", 77)

    world.settle()

    assert world.shopify_shows("SKU-009") == 77
    assert world.erp.state()["writes"] == 0
    assert world.outcomes() == [("applied", None), ("skipped", "echo")]


def test_order_brings_the_new_erp_stock_with_it(world):
    """The ERP's answer already holds its stock, so the hub does not wait for the ERP's webhook to know it."""
    world.shopify.place_order({"SKU-001": 2})
    world.send(world.webhooks("orders/"))
    world.step()

    [stock] = world.query("select * from stock_view where sku = 'SKU-001'")
    assert (stock.sold, stock.erp_available, stock.erp_seq, stock.expected) == (2, 498, 1, 498)
    [_order, check] = world.events()
    assert (check.source, check.topic, check.entity) == ("repair", "stock.check", "stock:SKU-001")

    world.settle()
    from_erp = [event for event in world.events() if event.source == "erp"]
    assert [(event.status, event.reason) for event in from_erp] == [("skipped", "echo")]


# 7
@pytest.mark.parametrize("signature", [None, "", "wrong", "ü"], ids=["changed body", "empty", "wrong", "not ascii"])
def test_bad_signature_is_refused_and_not_stored(world, signature):
    world.shopify.place_order({"SKU-001": 1})
    world.erp.set_stock("SKU-001", 9)
    for path, webhook, header in [
        ("/webhooks/shopify", world.shopify.waiting()[0], "X-Shopify-Hmac-Sha256"),
        ("/webhooks/erp", world.erp.waiting()[0], "X-ERP-Signature"),
    ]:
        headers, body = json.loads(webhook["headers"]), webhook["body"]
        if signature is None:
            body = body.replace(b"SKU-001", b"SKU-002")
        else:
            headers[header] = signature
        assert world.receive(path, httpx.Headers(headers, encoding="utf-8"), body) == 401
        del headers[header]
        assert world.receive(path, httpx.Headers(headers), body) == 401

    assert world.events() == []


# 8
def deliver_order(world, change):
    """Deliver a new order whose body was changed before Shopify signed it."""
    original = world.shopify._order_body
    world.shopify._order_body = lambda number: change(original(number))
    try:
        world.shopify.place_order({"SKU-001": 1})
    finally:
        world.shopify._order_body = original
    [webhook] = world.webhooks("orders/")
    body = json.loads(webhook["body"])
    world.send([webhook])
    return body


def test_unreadable_order_is_kept_not_lost(world):
    body = deliver_order(world, lambda order: {"id": order["id"], "name": order["name"]})

    [event] = world.events("order:%")
    assert (event.status, event.reason, event.order_id) == ("dead", "validation", 1001)
    assert event.payload == body

    queue.replay(world.conn, "Nishant")
    world.work()
    [event] = world.events("order:%")
    assert (event.status, event.reason, event.attempts) == ("dead", "validation", 1)
    assert world.erp_orders() == {}


def test_order_without_a_usable_id_is_kept_too(world):
    deliver_order(world, lambda order: order | {"id": "what"})
    deliver_order(world, lambda order: [])

    assert [(event.status, event.reason, event.order_id) for event in world.events()] == [
        ("dead", "validation", None)] * 2


# 9
def test_unknown_sku_parks_one_order_and_blocks_nothing(world):
    world.shopify.place_order({"NEW-1": 1})
    good = world.shopify.place_order({"SKU-001": 1})

    world.settle()

    [parked, applied] = world.events("order:%")
    assert (parked.status, parked.reason, parked.attempts) == ("dead", "unknown_sku", 1)
    assert applied.status == "applied"
    assert list(world.erp_orders()) == [good]


# 10
def test_stock_webhook_before_its_order_is_not_a_conflict(world):
    world.shopify.place_orders(20)

    world.send(world.webhooks("inventory_levels/"))
    world.work()
    settled = world.value("select count(*) from events where settled")
    world.settle()

    assert settled >= 1
    assert world.conflicts() == []
    assert len(world.erp_orders()) == 20
    assert world.open_events() == 0
    world.assert_stock_is_equal()


# 11
def test_refund_edit_and_cancel_keep_stock_in_step(world):
    order = world.shopify.place_order({"SKU-001": 2, "SKU-002": 1})
    world.settle()

    for change, left in [
        (lambda: world.shopify.edit_order(order, {"SKU-001": 5}), 495),
        (lambda: world.shopify.edit_order(order, {"SKU-001": 0}), 500),
        (lambda: world.shopify.cancel_order(order), 500),
    ]:
        change()
        world.settle()
        assert world.shopify_shows("SKU-001") == left
        world.assert_stock_is_equal()

    assert world.shopify_shows("SKU-002") == 500
    assert world.erp_orders()[order]["cancelled"] is True
    assert world.value("select units from order_state") == {}
    assert world.conflicts() == []
    assert world.open_events() == 0


# 12
def test_sale_in_flight_is_not_put_back_on_sale(world):
    world.http.post("http://shop/_mock/faults", json={"hold": True})
    world.shopify.place_order({"SKU-003": 4})
    world.erp.set_stock("SKU-003", 520)

    world.deliver()
    world.work()
    assert world.shopify_shows("SKU-003") == 496

    world.http.post("http://shop/_mock/faults", json={"hold": False})
    world.settle()

    assert (world.shopify_shows("SKU-003"), world.erp.state()["stock"]["SKU-003"]) == (516, 516)
    assert world.conflicts() == []


# 13
def test_two_workers_never_run_one_entity_at_once(world):
    numbers = world.shopify.place_orders(100)
    wanted = {}
    for units in (1, 2, 3):
        for number in numbers:
            sku = json.loads(world.shopify._order(number)["lines"])[0]["sku"]
            wanted[number] = (sku, units + number % 3)
            world.shopify.edit_order(number, {sku: wanted[number][1]})
    webhooks = world.shopify.waiting()
    Random(13).shuffle(webhooks)
    world.send(webhooks)

    lock, running, most = Lock(), Counter(), Counter()

    def watch(request, call):
        with lock:
            running[request.url.path] += 1
            most[request.url.path] = max(most[request.url.path], running[request.url.path])
        try:
            sleep(0.001)  # leaves time for a second call to overlap
            return call(request)
        finally:
            with lock:
                running[request.url.path] -= 1

    world.around_erp = watch
    world.run_workers(6, until=lambda: not world.skip_waits() and not world.value(
        "select count(*) from events where status in ('pending','in_progress')"))
    world.around_erp = None
    world.settle()

    assert set(most.values()) == {1}
    assert len(most) == 100
    for number, (sku, units) in wanted.items():
        assert world.erp_units(number)[sku] == units
    assert world.open_events() == 0
    world.assert_stock_is_equal()


# 14
def test_crash_after_erp_write_is_safe(world):
    order = world.shopify.place_order({"SKU-001": 1})
    world.send(world.webhooks("orders/"))

    def die_after_the_write(request, call):
        assert call(request).status_code == 201
        raise Killed

    world.around_erp = die_after_the_write
    with pytest.raises(Killed):
        world.step()
    world.around_erp = None

    [held] = world.events("order:%")
    assert (held.status, held.claim_no) == ("in_progress", 1)
    assert world.step() is False, "nobody may touch the event while its lease runs"

    world.conn.execute("update events set lease_until = now() - interval '1 second' where id = %s", (held.id,))
    queue.reap(world.conn, max_attempts=3)
    world.settle()

    assert list(world.erp_orders()) == [order]
    assert world.erp.state()["writes"] == 1
    assert [event.status for event in world.events("order:%")] == ["applied"]
    with pytest.raises(queue.LostClaim):
        queue.finish(world.conn, held, "applied")
    world.assert_stock_is_equal()


# 15
def test_event_that_always_kills_the_worker_is_parked(world):
    world.shopify.place_order({"SKU-001": 1})
    world.send(world.webhooks("orders/"))

    def die(request, call):
        raise Killed

    world.around_erp = die
    for _ in range(3):
        with pytest.raises(Killed):
            world.step()
        world.conn.execute("update events set lease_until = now() - interval '1 second' where status = 'in_progress'")
        assert queue.reap(world.conn, max_attempts=world.settings.max_attempts) == 1

    [event] = world.events("order:%")
    assert (event.status, event.reason, event.attempts) == ("dead", "crashed", 3)
    assert world.step() is False


# 16
def test_shopify_says_wait_or_sign_in_again(world):
    world.erp.set_stock("SKU-001", 90)
    world.deliver()
    world.http.post("http://shop/_mock/faults", json={"throttle": 1})
    world.step()

    [event] = world.events()
    assert (event.status, event.reason, event.attempts) == ("pending", "rate_limited", 1)
    waits = world.value("select extract(epoch from next_attempt_at - now()) from events")
    assert Decimal("0.8") < waits <= 1
    world.settle()
    assert world.shopify_shows("SKU-001") == 90

    world.shopify.expire_tokens()
    world.erp.set_stock("SKU-002", 91)
    world.settle()
    assert world.shopify_shows("SKU-002") == 91
    [event, _echo] = world.events("stock:SKU-002")
    assert (event.status, event.attempts) == ("applied", 1)


# 19
def test_orders_from_before_the_start_date_are_left_alone(new_world):
    world = new_world(orders_since="2026-11-03")
    world.shopify.place_order({"SKU-001": 1})

    world.settle()

    assert world.outcomes("order:%") == [("skipped", "before_start")]
    assert world.erp_orders() == {}


# The canonical order


def test_webhook_and_graphql_become_the_same_order(world):
    numbers = world.shopify.place_orders(30)
    world.shopify.edit_order(numbers[0], {"SKU-001": 0, "SKU-080": 7})
    world.shopify.cancel_order(numbers[1])
    from_webhooks = {}
    for webhook in world.webhooks("orders/"):
        order = orders.from_webhook(json.loads(webhook["body"]))
        from_webhooks[order["id"]] = order

    for number in numbers:
        read, _version = world.shopify_client.order(number)
        assert read == from_webhooks[number]
        assert orders.content_hash(read) == orders.content_hash(from_webhooks[number])
    assert {order["email"] for order in from_webhooks.values()} >= {None, "buyer1001@example.com"}


def test_canonical_order():
    order = orders.from_webhook({
        "id": 1001, "name": "#1001", "created_at": "2026-11-02T04:00:37-05:00", "cancelled_at": None,
        "email": "", "currency": "USD", "current_total_price": "1490.00", "phone": "+12025550100",
        "line_items": [
            {"sku": "SKU-009", "quantity": 4, "current_quantity": 3, "price": "149.00"},
            {"sku": "SKU-005", "quantity": 2, "current_quantity": 0, "price": "9.99"},
            {"sku": "SKU-001", "quantity": 1, "current_quantity": 1, "price": "0.50"}]})

    assert order == {
        "id": 1001, "name": "#1001", "created_at": "2026-11-02T09:00:37Z", "cancelled": False, "email": None,
        "currency": "USD", "total": "1490", "lines": [
            {"sku": "SKU-001", "quantity": 1, "price": "0.5"}, {"sku": "SKU-009", "quantity": 3, "price": "149"}]}


def test_database_holds_nothing_else_about_a_customer(world):
    world.shopify.place_order({"SKU-001": 1})
    world.deliver()

    stored = json.dumps([event.payload for event in world.events()])

    assert "buyer1001@example.com" in stored
    assert not any(word in stored for word in ("phone", "+1202", "address", "Street", "last_name"))


# Stock webhooks that concern nobody


def test_stock_of_unknown_items_and_other_locations_is_skipped(world):
    world.conn.execute("delete from sku_map where sku = 'SKU-001'")
    world.shopify.set_stock("SKU-001", 1)
    world.erp.set_stock("SKU-001", 2)
    world.deliver()
    world.shopify.location_id = 2
    world.shopify.set_stock("SKU-002", 3)
    world.settle()

    assert world.outcomes() == [("skipped", "unmapped"), ("skipped", "unmapped"), ("skipped", "other_location")]
    assert world.shopify_shows("SKU-002") == 3


# What each answer means


def answers(status, **kwargs):
    return lambda request, call: httpx.Response(status, **kwargs)


def refuses(error):
    def raise_it(request, call):
        raise error
    return raise_it


@pytest.mark.parametrize("erp_does, status, reason", [
    (refuses(httpx.ConnectError("x")), "pending", "erp_unavailable"),
    (refuses(httpx.ReadTimeout("x")), "pending", "erp_unavailable"),
    (answers(408), "pending", "erp_unavailable"),
    (answers(425), "pending", "erp_unavailable"),
    (answers(503, text="<html>"), "pending", "erp_unavailable"),
    (answers(429, headers={"Retry-After": "30"}), "pending", "rate_limited"),
    (answers(401), "dead", "auth"),
    (answers(403), "dead", "auth"),
    (answers(422, json={"code": "credit_hold"}), "dead", "credit_hold"),
    (answers(422, text="no"), "dead", "validation"),
    (answers(404), "dead", "validation"),
    (answers(200, text="not json"), "pending", "internal_error"),
], ids=["refused", "timeout", "408", "425", "503", "429", "401", "403", "422 with a code", "422", "404", "not json"])
def test_answer_of_the_erp_decides_between_retry_and_park(world, erp_does, status, reason):
    world.shopify.place_order({"SKU-001": 1})
    world.send(world.webhooks("orders/"))
    world.around_erp = erp_does

    world.step()

    [event] = world.events("order:%")
    assert (event.status, event.reason, event.attempts) == (status, reason, 1)
    if reason == "rate_limited":
        assert 28 < world.value("select extract(epoch from next_attempt_at - now()) from events") <= 30


@pytest.mark.parametrize("code, error, reason", [
    ("INTERNAL_SERVER_ERROR", errors.Retry, "shopify_unavailable"),
    ("IDEMPOTENCY_CONCURRENT_REQUEST", errors.Retry, "shopify_unavailable"),
    ("IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED", errors.Retry, "shopify_unavailable"),
    ("CHANGE_FROM_QUANTITY_STALE", errors.Settle, None),
    ("ACCESS_DENIED", errors.Park, "auth"),
    ("ITEM_NOT_STOCKED_AT_LOCATION", errors.Park, "not_stocked"),
    ("SOMETHING_NEW", errors.Park, "validation"),
    (None, errors.Park, "validation"),
])
def test_graphql_error_decides_between_retry_and_park(code, error, reason):
    found = errors.from_code(code, "message")

    assert type(found) is error
    assert getattr(found, "reason", None) == reason


def test_shopify_errors_are_found_in_a_200(world, monkeypatch):
    def answer_with(body):
        monkeypatch.setattr(world.shopify, "_graphql", lambda request: httpx.Response(200, json=body))

    answer_with({"errors": [{"message": "no", "extensions": {"code": "ACCESS_DENIED"}}]})
    with pytest.raises(errors.Park):
        world.shopify_client.available(9001)
    answer_with({"data": {"inventorySetQuantities": {"userErrors": [
        {"code": "IDEMPOTENCY_CONCURRENT_REQUEST", "field": None, "message": "busy"}]}}})
    with pytest.raises(errors.Retry):
        world.shopify_client.set_available(9001, 1, 500, "key")


def test_wrong_shopify_secret_parks_as_auth(world):
    world.shopify.expire_tokens()
    world.shopify.client_secret = "changed"
    world.erp.set_stock("SKU-001", 1)
    world.erp.deliver(world.http)

    world.step()

    assert world.outcomes() == [("dead", "auth")]


def test_line_without_a_sku_is_parked_before_the_erp_sees_it(world):
    def without_sku(order):
        order["line_items"][0]["sku"] = ""
        return order

    deliver_order(world, without_sku)
    world.work()

    assert world.outcomes("order:%") == [("dead", "missing_sku")]
    assert world.erp.state()["writes"] == 0


def test_item_that_is_not_stocked_is_parked(world):
    world.shopify.unstock("SKU-001")
    world.erp.set_stock("SKU-001", 9)

    world.settle()

    assert world.outcomes() == [("dead", "not_stocked")]


def test_every_event_is_logged_once_without_its_payload(world, caplog):
    caplog.set_level(logging.INFO, logger="hub")
    world.shopify.place_order({"SKU-001": 1})
    world.send(world.webhooks("orders/"))
    world.step()

    [line] = [json.loads(record.message) for record in caplog.records if record.name.startswith("hub")]
    assert line.pop("ms") >= 0
    [event] = world.events("order:%")
    assert line == {"id": event.id, "entity": "order:1001", "source": "shopify", "attempt": 1, "outcome": "applied"}


# SKU map


def test_pairing_lists_what_only_one_side_has(world):
    world.erp.db.execute("delete from stock where sku = 'SKU-001'")
    world.erp.db.execute("insert into stock values ('ERP-ONLY', 5, 0)")
    world.shopify.unstock("SKU-002")

    result = world.pair()

    assert result == {"paired": 78, "only_in_shopify": ["SKU-001"], "only_in_erp": ["ERP-ONLY", "SKU-002"]}
    assert world.value("select count(*) from sku_map") == 78
    assert world.value("select count(*) from stock_state") == 78


def test_pairing_again_keeps_what_the_hub_knows(world):
    world.shopify.place_order({"SKU-001": 2})
    world.settle()
    before = world.query("select * from stock_state order by sku")

    world.pair()

    assert world.query("select * from stock_state order by sku") == before


@pytest.mark.parametrize("first_is_stocked", [True, False])
def test_pairing_stops_if_a_sku_belongs_to_two_variants(world, first_is_stocked):
    world.shopify.db.execute("insert into items values (9999, 'SKU-001', 5)")
    if not first_is_stocked:
        world.shopify.db.execute("update items set available = null where id = 9001")

    with pytest.raises(ValueError, match="SKU-001"):
        world.pair()

    assert world.value("select count(*) from sku_map") == 80


# Settings


def test_live_mode_refuses_demo_values():
    root = Path(__file__).parent.parent
    demo = Settings(_env_file=root / ".env.example")
    assert demo.sync_mode == "mock"
    real = {"sync_mode": "live", "dashboard_password": "a", "hub_token": "b", "shopify_shop": "real.myshopify.com",
            "shopify_client_id": "c", "shopify_client_secret": "d", "shopify_location_id": 7001, "erp_base_url": "https://erp.example",
            "erp_token": "e", "erp_webhook_secret": "f", "database_url": "postgresql://hub:g@db/hub"}

    assert Settings(_env_file=root / ".env.example", **real).shopify_url == "https://real.myshopify.com"
    for name in real.keys() - {"sync_mode"}:
        with pytest.raises(ValidationError, match=name.upper()):
            Settings(_env_file=root / ".env.example", **{k: v for k, v in real.items() if k != name})
