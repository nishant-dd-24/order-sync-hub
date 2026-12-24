"""The adapter for Odoo 20, against an Odoo in memory. The hub around it is the real one."""

import base64
from decimal import Decimal
from random import Random
from threading import Thread
from time import sleep
from types import SimpleNamespace

import httpx
import pytest

from hub import connect, drift, errors, odoo, queue
from hub.clients import Erp
from fake_odoo import FakeOdoo
from support import World, fresh_schema
from test_storm import storm

PASSWORD = {"Authorization": "Basic " + base64.b64encode(b"hub:erp-secret").decode()}


class OdooWorld(World):
    """The shop, the hub, and Odoo where the mock ERP usually is."""

    def __init__(self, url: str, **settings):
        super().__init__(url, **settings)
        self.erp = FakeOdoo()
        self.erp.reachable = lambda: not self.erp_down
        self.erp_client = odoo.Odoo(self.settings, self.http)

    def erp_orders(self) -> dict[int, dict]:
        return {int(order["client_order_ref"].removeprefix("shopify:")): {
                    **order, "lines": [{"sku": sku, "quantity": units} for sku, units, _ in order["lines"] if units]}
                for order in self.erp.found()}

    def end_holds(self) -> None:
        """Every lease runs out. What nobody finished is pending again."""
        self.conn.execute("update events set lease_until = now() - interval '1 second' where status = 'in_progress'")
        queue.reap(self.conn, max_attempts=self.settings.max_attempts)


@pytest.fixture
def new_world():
    worlds = []
    with fresh_schema() as url:
        def make(**settings):
            worlds.append(OdooWorld(url, **settings))
            worlds[-1].pair()
            return worlds[-1]
        yield make
        for world in worlds:
            world.close()


@pytest.fixture
def world(new_world):
    return new_world()


@pytest.fixture
def client():
    """The adapter and its Odoo, without the hub around them."""
    fake = FakeOdoo()
    return odoo.Odoo(settings(), httpx.Client(transport=httpx.MockTransport(fake.handle))), fake


def settings(**values):
    return SimpleNamespace(**{"erp_base_url": "http://erp", "erp_token": "erp-token", "erp_webhook_secret": "erp-secret",
                              "erp_database": "", "lease_seconds": 60} | values)


def an_order(*lines, total=None, **values) -> dict:
    lines = [{"sku": sku, "quantity": units, "price": price} for sku, units, price in lines]
    total = total or str(sum(line["quantity"] * Decimal(line["price"]) for line in lines))
    return {"id": 1001, "name": "#1001", "created_at": "2026-11-02T08:45:00Z", "cancelled": False,
            "email": "buyer@example.com", "currency": "USD", "total": total, "lines": lines} | values


def put(client, order: dict) -> tuple:
    return client[0].put_order("shopify:1001", order, key="k")


def read_back(client) -> dict:
    return dict(client[0].orders("2026-11-01T00:00:00Z"))


# Orders


def test_an_order_becomes_a_confirmed_sale_order(world):
    number = world.shopify.place_order({"SKU-001": 2, "SKU-002": 1})

    world.settle()

    [order] = world.erp.found(f"shopify:{number}")
    assert (order["state"], order["origin"], order["email"]) == (
        "sale", f"#{number} (2026-11-02)", f"buyer{number}@example.com")
    assert world.erp_units(number) == {"SKU-001": 2, "SKU-002": 1}
    assert world.value("select erp_id from order_state") == f"S{order['id']:05}"
    assert world.erp.state()["stock"]["SKU-001"] == 498
    assert world.drift()["items"] == []
    world.assert_stock_is_equal()


def test_a_changed_order_keeps_its_lines(client):
    put(client, an_order(("SKU-001", 3, "10"), ("SKU-002", 1, "5.5")))

    _, stock = put(client, an_order(("SKU-001", 1, "10"), ("SKU-003", 2, "7")))

    [order] = client[1].found()
    assert order["lines"] == [("SKU-001", 1, 10), ("SKU-002", 0, 5.5), ("SKU-003", 2, 7)]
    assert {sku: figure["available"] for sku, figure in stock.items()} == {"SKU-001": 499, "SKU-002": 500, "SKU-003": 498}
    assert order["state"] == "sale"

    put(client, an_order(("SKU-002", 4, "5.5")))
    assert client[1].found()[0]["lines"] == [("SKU-001", 0, 10), ("SKU-002", 4, 5.5), ("SKU-003", 0, 7)]


def test_the_order_date_belongs_to_odoo(client):
    """A real Odoo 20 turned fewer units into a return after the hub had written Shopify's date there."""
    put(client, an_order(("SKU-001", 5, "10")))
    assert client[1].found()[0]["date_order"] == client[1].found()[0]["deadline"]
    _, stock = put(client, an_order(("SKU-001", 1, "10")))
    assert stock["SKU-001"]["available"] == 499
    _, stock = put(client, an_order(("SKU-001", 4, "10")))
    assert stock["SKU-001"]["available"] == 496


def test_the_same_sku_on_two_lines(client):
    order = an_order(("SKU-001", 1, "10"), ("SKU-001", 2, "8"))
    put(client, order)
    put(client, order)
    assert client[1].found()[0]["lines"] == [("SKU-001", 1, 10), ("SKU-001", 2, 8)]
    assert read_back(client)["shopify:1001"]["lines"] == order["lines"]


def test_cancelling_gives_the_units_back(world):
    number = world.shopify.place_order({"SKU-001": 2})
    world.settle()
    world.shopify.cancel_order(number)
    world.settle()

    assert world.erp.found(f"shopify:{number}")[0]["state"] == "cancel"
    assert world.erp.state()["stock"]["SKU-001"] == 500
    assert world.drift()["items"] == []


def test_an_order_that_arrives_cancelled_never_takes_stock(client):
    _, stock = put(client, an_order(("SKU-001", 2, "10"), cancelled=True))
    assert client[1].found()[0]["state"] == "cancel"
    assert stock["SKU-001"]["available"] == 500
    assert "sale.order/action_confirm" not in client[1].calls


def test_repair_brings_back_an_order_cancelled_in_odoo(world):
    number = world.shopify.place_order({"SKU-001": 2})
    world.settle()
    world.erp.change_order(f"shopify:{number}", state="cancel")

    run = world.drift()
    assert ("cancelled", "false", "true") in [(i["field"], i["shopify_value"], i["erp_value"]) for i in run["items"]]
    drift.repair(world.conn, run["run_id"], "Asha")
    world.settle()

    [order] = world.erp.found()
    assert order["state"] == "sale"
    assert world.drift()["items"] == []
    world.assert_stock_is_equal()


def test_shipping_and_discounts_become_one_line(client):
    put(client, an_order(("SKU-001", 2, "10"), total="27.95"))
    [order] = client[1].found()
    assert (order["total"], order["lines"][-1]) == (27.95, ("SHOPIFY-EXTRAS", 1, 7.95))
    assert read_back(client)["shopify:1001"]["lines"] == [{"sku": "SKU-001", "quantity": 2, "price": "10"}]

    put(client, an_order(("SKU-001", 2, "10"), total="15"))
    assert client[1].found()[0]["total"] == 15
    put(client, an_order(("SKU-001", 2, "10"), total="20"))
    assert client[1].found()[0]["lines"][-1][:2] == ("SHOPIFY-EXTRAS", 0)
    assert client[1].found()[0]["total"] == 20


def test_odoo_adds_no_tax_and_no_discount_of_its_own(client):
    client[1].pricelist_discount = 10
    put(client, an_order(("SKU-001", 3, "19.99")))
    assert client[1].found()[0]["total"] == 59.97


def test_a_total_changed_in_odoo_is_a_difference(world):
    number = world.shopify.place_order({"SKU-001": 2})
    world.settle()
    world.erp.add_line(f"shopify:{number}", "SKU-009", 1, 5)
    world.erp.add_line(f"shopify:{number}", None, 0)
    assert {item["field"] for item in world.drift()["items"] if item["entity"].startswith("order")} == {"lines", "total"}


def test_half_a_unit_typed_in_odoo_is_a_difference(client):
    put(client, an_order(("SKU-001", 2, "10")))
    client[1].add_line("shopify:1001", "SKU-002", 1.5, 4)
    assert read_back(client)["shopify:1001"]["lines"][1]["quantity"] == 1.5


# What Odoo refuses


def parked(world) -> tuple[str, str]:
    [event] = [event for event in world.events("order:%") if event.status == "dead"]
    return event.reason, event.last_error


def test_an_unknown_sku_parks_the_order_and_writes_nothing(world):
    world.erp.db.execute("update products set default_code = 'OLD' where default_code = 'SKU-001'")
    world.shopify.place_order({"SKU-001": 1, "SKU-002": 1})
    world.settle()
    assert parked(world) == ("unknown_sku", "Odoo has no product with the SKU SKU-001")
    assert world.erp.found() == [] and world.erp.partners() == []


def test_two_products_with_one_sku_are_not_guessed(client):
    client[1].add_product("SKU-001")
    with pytest.raises(errors.Park, match="Two products in Odoo have the SKU SKU-001"):
        put(client, an_order(("SKU-001", 1, "10")))
    with pytest.raises(errors.Park, match="Two products in Odoo have the SKU SKU-001"):
        client[0].stock()


def test_extras_need_their_product(client):
    client[1].db.execute("delete from products where default_code = 'SHOPIFY-EXTRAS'")
    put(client, an_order(("SKU-001", 1, "10")))
    with pytest.raises(errors.Park, match="SHOPIFY-EXTRAS") as failure:
        put(client, an_order(("SKU-001", 1, "10"), total="12"))
    assert failure.value.reason == "unknown_sku"


def test_another_currency_parks_before_stock_is_taken(world):
    world.erp.currency = "EUR"
    world.shopify.place_order({"SKU-001": 1})
    world.settle()
    assert parked(world) == ("validation", "Odoo keeps this order in EUR, Shopify sold it in USD")
    queue.replay(world.conn, "Asha")
    world.settle()
    [order] = world.erp.found()
    assert order["state"] == "draft" and world.erp.state()["stock"]["SKU-001"] == 500


def test_fewer_units_than_delivered_parks_with_odoos_words(world):
    number = world.shopify.place_order({"SKU-001": 3})
    world.settle()
    world.erp.deliver_order(f"shopify:{number}")
    world.shopify.edit_order(number, {"SKU-001": 1})
    world.settle()
    reason, text = parked(world)
    assert reason == "validation" and "cannot be decreased below the amount already delivered" in text


def test_a_locked_order_parks(client):
    client[1].auto_lock = True
    put(client, an_order(("SKU-001", 3, "10")))
    with pytest.raises(errors.Park, match="locked order"):
        put(client, an_order(("SKU-001", 1, "10")))
    with pytest.raises(errors.Park, match="locked order"):
        put(client, an_order(("SKU-001", 3, "10"), cancelled=True))


# Customers


def test_a_customer_is_found_by_email(client):
    for number, email in enumerate(["a@example.com", "b@example.com", "a@example.com", None, None], 1):
        client[0].put_order(f"shopify:{number}", an_order(("SKU-001", 1, "10"), email=email), key="k")
    assert client[1].partners() == [("a@example.com", "a@example.com"), ("b@example.com", "b@example.com"),
                                    ("Shopify customer without email", None)]
    assert [order["email"] for order in read_back(client).values()] == ["a@example.com", "b@example.com", "a@example.com", None, None]


def test_a_new_email_moves_the_order_to_another_customer(client):
    put(client, an_order(("SKU-001", 1, "10")))
    put(client, an_order(("SKU-001", 1, "10"), email="new@example.com"))
    assert client[1].found()[0]["email"] == "new@example.com"


def test_two_orders_of_a_new_customer_at_once(client):
    def slow(request):
        answer = client[1].handle(request)
        if request.url.path.endswith("res.partner/search_read"):
            sleep(0.02)  # long enough for the others to look too
        return answer

    adapter = odoo.Odoo(settings(), httpx.Client(transport=httpx.MockTransport(slow)))
    threads = [Thread(target=adapter.put_order, args=(f"shopify:{number}", an_order(("SKU-001", 1, "10")), "k"))
               for number in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(client[1].found()) == 8
    assert len(client[1].partners()) == 1


# Interrupted halfway

CALLS = 8  # of a new order: look, products, customer, create it, create, read, confirm, stock


def test_how_many_calls_an_order_takes(client):
    put(client, an_order(("SKU-001", 1, "10")))
    assert len(client[1].calls) == CALLS


@pytest.mark.parametrize("answered", [False, True], ids=["refused", "answer lost"])
@pytest.mark.parametrize("broken", range(CALLS))
def test_a_new_order_interrupted_at_any_call(world, broken, answered):
    calls = iter(range(100))

    def around(request, call):
        if next(calls) != broken:
            return call(request)
        if answered:
            call(request)
            raise httpx.ReadTimeout("no answer")
        raise httpx.ConnectError("refused")

    number = world.shopify.place_order({"SKU-001": 2})
    world.erp.calls.clear()
    world.deliver()
    world.around_erp = around
    world.step()  # Only once: the wait before the next try can be close to zero.
    assert world.outcomes("order:%") in ([("pending", "erp_unavailable")], [("in_progress", "erp_unavailable")])
    world.end_holds()
    world.settle()

    [order] = world.erp.found()
    assert order["state"] == "sale" and world.erp_units(number) == {"SKU-001": 2}
    assert len(world.erp.partners()) == 1
    assert world.erp.state()["stock"]["SKU-001"] == 498
    assert world.drift()["items"] == []
    world.assert_stock_is_equal()


@pytest.mark.parametrize("failure, waits", [
    (httpx.ReadTimeout("late"), True), (httpx.RemoteProtocolError("cut"), True), (504, True),
    (httpx.ConnectError("refused"), False), (httpx.ConnectTimeout("refused"), False)], ids=str)
def test_a_create_that_odoo_may_still_finish_holds_the_order(world, failure, waits):
    """Looking again too early would not find the order yet, and would create it a second time.

    Not only this event would do so. Shopify often sends an update seconds after the order.
    """
    late = []

    def around(request, call):
        if not request.url.path.endswith("sale.order/create") or late:
            return call(request)
        late.append(request)
        if isinstance(failure, int):
            return httpx.Response(failure, text="<html>Gateway timeout</html>")
        raise failure

    number = world.shopify.place_order({"SKU-001": 2})
    world.deliver()
    world.around_erp = around
    world.step()
    world.shopify.edit_order(number, {"SKU-001": 3})
    world.deliver()
    world.skip_waits()
    if waits:
        seconds = world.value("select extract(epoch from lease_until - now()) from events where status = 'in_progress'")
        assert 115 < seconds <= 120
        world.work()
        assert world.erp.found() == [], "nobody may touch the order while Odoo may still be busy with it"
        world.erp.handle(late[0])  # Odoo finishes it after the hub has given up.
        world.end_holds()
    world.settle()
    [order] = world.erp.found()
    assert (order["state"], order["lines"]) == ("sale", [("SKU-001", 3, order["lines"][0][2])])
    world.assert_stock_is_equal()


def test_a_late_change_never_undoes_a_newer_one(world):
    number = world.shopify.place_order({"SKU-001": 2})
    world.settle()
    late = []

    def around(request, call):
        if not request.url.path.endswith("sale.order/write") or late:
            return call(request)
        late.append(request)
        raise httpx.ReadTimeout("late")

    world.around_erp = around
    world.shopify.edit_order(number, {"SKU-001": 5})
    world.deliver()
    world.step()
    world.shopify.edit_order(number, {"SKU-001": 1})
    world.deliver()
    world.skip_waits()
    world.work()
    assert world.erp_units(number) == {"SKU-001": 2}
    world.erp.handle(late[0])
    world.end_holds()
    world.settle()
    assert world.erp_units(number) == {"SKU-001": 1}
    world.assert_stock_is_equal()


def test_two_orders_with_one_reference_are_never_hidden(world):
    number = world.shopify.place_order({"SKU-001": 2})
    world.settle()
    copy = world.erp.copy_order(f"shopify:{number}")
    assert {(i["field"], i["erp_value"]) for i in world.drift()["items"] if i["field"] == "lines"} != set()

    world.shopify.edit_order(number, {"SKU-001": 1})
    world.settle()
    assert parked(world) == ("validation", f"Odoo has 2 orders with the reference shopify:{number}. Cancel all but one")

    world.erp.db.execute("update orders set state = 'cancel' where id = ?", (copy,))
    queue.replay(world.conn, "Asha")
    world.settle()
    assert world.open_events() == 0
    assert [(order["state"], order["lines"][0][1]) for order in world.erp.found()] == [("sale", 1), ("cancel", 2)]
    assert world.drift()["items"] == []


def test_an_order_never_outlives_half_its_lease(client, monkeypatch):
    """After the lease another worker may take the order. Two at once could create it twice."""
    now, allowed = [1000.0], []
    monkeypatch.setattr(odoo.time, "monotonic", lambda: now[0])

    def slow(request):
        allowed.append((now[0] - 1000, request.extensions["timeout"]["read"]))
        now[0] += min(14, request.extensions["timeout"]["read"])
        return client[1].handle(request)

    adapter = odoo.Odoo(settings(), httpx.Client(transport=httpx.MockTransport(slow)))
    with pytest.raises(errors.Retry, match="too long"):
        adapter.put_order("shopify:1001", an_order(("SKU-001", 1, "10")), key="k")
    assert now[0] - 1000 <= 30
    assert all(start + timeout <= 30 for start, timeout in allowed)


# Stock


def test_stock_is_what_no_order_has_claimed(client):
    client[1].add_product("HALF", 7.9)
    client[1].add_product("GIFT-CARD", 3, storable=False)
    client[1].add_product(None, 3)
    put(client, an_order(("SKU-001", 2, "10"), ("HALF", 1, "1"), ("GIFT-CARD", 1, "25")))
    stock = client[0].stock()
    assert (stock["SKU-001"][0], stock["HALF"][0]) == (498, 6)
    assert len(stock) == 81 and "GIFT-CARD" not in stock and "SHOPIFY-EXTRAS" not in stock


def test_more_claimed_than_there_is(world):
    world.erp.set_stock("SKU-001", 1)
    world.settle()
    world.shopify.place_order({"SKU-001": 3})
    world.settle()
    assert world.erp.state()["stock"]["SKU-001"] == -2
    assert world.shopify_shows("SKU-001") == 0


def test_a_long_list_of_products_and_orders(client):
    for number in range(450):
        client[1].add_product(f"MORE-{number}", number)
    client[1].db.execute("insert into partners (name, email) values ('x', 'x@example.com')")
    for number in range(450):
        client[1].db.execute("""insert into orders (client_order_ref, state, date_order, partner_id, currency)
                                values (?, 'sale', '2026-11-02 08:00:00', 1, 'USD')""", (f"shopify:{number}",))
    assert len(client[0].stock()) == 530
    assert len(read_back(client)) == 450


def test_only_this_shops_orders_since_the_date_are_read(client):
    for reference, origin in [("shopify:1", "#1 (2026-10-31)"), ("shopify:2", "#2 (2026-11-01)"), ("PO-77", "PO-77 (2026-11-05)"),
                              (None, None), ("shopify:3", "Somebody wrote here"), ("shopify:4", None)]:
        client[1].db.execute("""insert into orders (client_order_ref, origin, state, date_order, partner_id, currency)
                                values (?, ?, 'sale', '2026-12-24 00:00:00', 1, 'USD')""", (reference, origin))
    client[1].db.execute("insert into partners (name) values ('x')")
    assert list(read_back(client)) == ["shopify:2", "shopify:3", "shopify:4"]


# Webhooks


def test_a_stock_count_in_odoo_reaches_the_shop(world):
    world.erp.set_stock("SKU-001", 120)
    world.settle()
    assert world.shopify_shows("SKU-001") == 120
    assert ("applied", None) in world.outcomes("stock:SKU-001")


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Basic"}, {"Authorization": "Bearer erp-secret"}, {"Authorization": "Bäsic".encode()},
    {"Authorization": "Basic " + base64.b64encode(b"hub:wrong").decode()}], ids=["none", "empty", "bearer", "not ascii", "wrong"])
def test_a_webhook_without_the_password_is_refused(world, headers):
    before = len(world.erp.calls)
    assert world.http.post("http://hub/webhooks/erp", json={"product_id": 1}, headers=headers).status_code == 401
    assert world.events() == [] and len(world.erp.calls) == before


def test_no_figure_from_a_webhook_is_believed(world):
    body = {"product_id": 1, "quantity": 9999, "available": 9999}
    assert world.http.post("http://hub/webhooks/erp", json=body, headers=PASSWORD).status_code == 200
    [event] = world.events()
    assert (event.entity, event.payload) == ("stock:SKU-001", {"available": 500})


def test_a_webhook_for_something_the_shop_does_not_sell(world):
    for product in (world.erp.add_product(None, 5), world.erp.add_product("NOT-SOLD", 5), 99999):
        assert world.http.post("http://hub/webhooks/erp", json={"product_id": product}, headers=PASSWORD).status_code == 200
    assert world.outcomes() == [("skipped", "unmapped")] * 3


def test_a_webhook_without_the_product_says_what_is_missing(client):
    with pytest.raises(errors.Park, match="Add the field Product"):
        client[0].read_webhook(httpx.Headers(PASSWORD), b'{"_model": "stock.quant", "_id": 5}')


def test_the_figure_read_first_never_replaces_a_later_one(world):
    """Two webhooks at once: the first one's answer is on its way while the stock changes again."""
    inside = []

    def around(request, call):
        answer = call(request)
        if not inside:
            inside.append(True)
            world.erp.db.execute("update products set on_hand = 7 where default_code = 'SKU-001'")
            world.http.post("http://hub/webhooks/erp", json={"product_id": 1}, headers=PASSWORD)
        return answer

    world.around_erp = around
    world.http.post("http://hub/webhooks/erp", json={"product_id": 1}, headers=PASSWORD)
    world.around_erp = None
    assert [event.payload["available"] for event in world.events()] == [7, 500]
    world.settle()
    assert world.shopify_shows("SKU-001") == 7


def test_a_lost_webhook_is_found_by_the_nightly_check(world):
    """Odoo sends each webhook once."""
    world.erp.db.execute("update products set on_hand = 7 where default_code = 'SKU-001'")
    world.settle()
    run = world.drift()
    assert [(i["entity"], i["shopify_value"], i["erp_value"]) for i in run["items"]] == [("stock:SKU-001", "500", "7")]


# The API itself


def answering(status: int, **content):
    return odoo.Odoo(settings(), httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, **content))))


@pytest.mark.parametrize("status, name, kind, reason", [
    (401, "werkzeug.exceptions.Unauthorized", errors.Park, "auth"),
    (403, "odoo.exceptions.AccessError", errors.Park, "auth"),
    (404, "odoo.exceptions.MissingError", errors.Park, "validation"),
    (409, "odoo.exceptions.LockError", errors.Retry, "rate_limited"),
    (422, "odoo.exceptions.ValidationError", errors.Park, "validation"),
    (500, "psycopg2.errors.SerializationFailure", errors.Retry, "rate_limited"),
    (500, "odoo.exceptions.ConcurrencyError", errors.Retry, "rate_limited"),
    (500, "builtins.ValueError", errors.Park, "validation"),
])
def test_what_an_error_means(status, name, kind, reason):
    with pytest.raises(kind) as failure:
        answering(status, json={"name": name, "message": "Some words", "debug": "secret traceback"}).ping()
    assert failure.value.reason == reason
    assert "traceback" not in str(failure.value)


@pytest.mark.parametrize("status, kind", [(502, errors.Retry), (503, errors.Retry), (301, errors.Park)])
def test_an_answer_that_is_not_from_odoo(status, kind):
    with pytest.raises(kind):
        answering(status, text="<html>").ping()


def test_a_busy_odoo_is_not_down(world):
    """Orders for the same SKU at once make Odoo give up on some of them."""
    world.shopify.place_order({"SKU-001": 1})
    world.deliver()
    busy = httpx.Response(500, json={"name": "psycopg2.errors.SerializationFailure", "message": "could not serialize access"})
    world.around_erp = lambda request, call: busy
    world.step()
    world.around_erp = None
    assert world.outcomes("order:%") == [("pending", "rate_limited")]
    assert world.query("select * from endpoints where not ok") == []
    world.settle()
    assert world.erp.found()[0]["state"] == "sale"


def test_a_long_message_is_cut():
    with pytest.raises(errors.Park) as failure:
        answering(422, json={"name": "odoo.exceptions.UserError", "message": "x" * 5000}).ping()
    assert len(str(failure.value)) < 400


@pytest.mark.parametrize("database", ["", "shop-live"])
def test_the_database_is_named_only_if_there_is_one(database):
    seen = []
    adapter = odoo.Odoo(settings(erp_database=database, erp_base_url="http://erp/"), httpx.Client(
        transport=httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200, json={}))))
    adapter.ping()
    assert str(seen[0].url) == "http://erp/json/2/res.users/context_get"
    assert seen[0].headers.get("X-Odoo-Database") == (database or None)
    assert seen[0].headers["Authorization"] == "bearer erp-token"


# The switch


@pytest.mark.parametrize("mode, kind", [("mock", Erp), ("live", odoo.Odoo)])
def test_sync_mode_chooses_the_erp(world, mode, kind):
    shopify, erp = connect.clients(world.settings.model_copy(update={"sync_mode": mode}), world.http)
    assert type(erp) is kind
    assert shopify.settings.shopify_url.startswith("https://" if mode == "live" else "http://")


# Everything at once


@pytest.mark.parametrize("seed", [1, 2, 3, 18])
def test_storm_with_odoo(seed):
    with fresh_schema() as url:
        world = OdooWorld(url, settle_seconds=6)
        try:
            world.pair()
            storm(world, Random(seed))
        finally:
            world.close()
