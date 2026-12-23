import base64
import hashlib
import hmac
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
import pytest

from mocks.erp import Erp
from mocks.shopify import Shopify

ROOT = Path(__file__).parent.parent
GRAPHQL = ROOT / "hub" / "graphql"
LOCATION = "gid://shopify/Location/1"
ALL_ORDERS = "created_at:>='2026-11-01T00:00:00Z'"


def new_shopify(state=":memory:"):
    return Shopify(state, "http://hub", client_id="app", client_secret="shop-secret")


def new_erp(state=":memory:"):
    return Erp(state, "http://hub", token="erp-token", webhook_secret="erp-secret")


@pytest.fixture
def shopify():
    return new_shopify()


@pytest.fixture
def erp():
    return new_erp()


class Hub:
    """Receives webhooks and answers with a status the test chooses."""

    def __init__(self, status=200):
        self.status = status
        self.received = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.answer))

    def answer(self, request):
        self.received.append(request)
        return httpx.Response(self.status)

    def topics(self):
        return [request.headers["X-Shopify-Topic"] for request in self.received]


def shop_client(shopify):
    client = httpx.Client(transport=httpx.MockTransport(shopify.handle), base_url="http://shop")
    client.headers["X-Shopify-Access-Token"] = sign_in(client).json()["access_token"]
    return client


def sign_in(client, secret="shop-secret"):
    return client.post("/admin/oauth/access_token", data={
        "grant_type": "client_credentials", "client_id": "app", "client_secret": secret})


def erp_client(erp, token="erp-token"):
    return httpx.Client(transport=httpx.MockTransport(erp.handle), base_url="http://erp",
                        headers={"Authorization": f"Bearer {token}"})


def document(name):
    text = (GRAPHQL / f"{name}.graphql").read_text()
    if "...OrderFields" in text:
        text += (GRAPHQL / "OrderFields.graphql").read_text()
    return text


def ask(client, name, **variables):
    return client.post("/admin/api/2026-10/graphql.json",
                       json={"query": document(name), "variables": variables})


def data(client, name, **variables):
    answer = ask(client, name, **variables)
    assert answer.status_code == 200
    assert "errors" not in answer.json(), answer.json()["errors"]
    return answer.json()["data"]


def set_available(client, sku_number, quantity, change_from, key="key-1", location=LOCATION):
    return data(client, "SetAvailable", key=key, input={
        "name": "available", "reason": "correction",
        "quantities": [{"inventoryItemId": f"gid://shopify/InventoryItem/{9000 + sku_number}",
                        "locationId": location, "quantity": quantity, "changeFromQuantity": change_from}],
    })["inventorySetQuantities"]["userErrors"]


def shop_stock(shopify, sku):
    return shopify.state()["stock"][sku]


# Signatures


def test_shopify_signs_the_raw_body(shopify):
    hub = Hub()
    shopify.place_order({"SKU-001": 2, "SKU-002": 1})
    shopify.deliver(hub.client)

    assert hub.topics() == ["orders/create", "inventory_levels/update", "inventory_levels/update"]
    for request in hub.received:
        digest = hmac.new(b"shop-secret", request.content, hashlib.sha256).digest()
        assert request.headers["X-Shopify-Hmac-Sha256"] == base64.b64encode(digest).decode()
        assert request.url.path == "/webhooks/shopify"


def test_shopify_webhook_ids_tell_deliveries_apart_and_the_event_id_does_not(shopify):
    hub = Hub()
    shopify.place_order({"SKU-001": 2, "SKU-002": 1})
    shopify.deliver(hub.client)

    assert len({request.headers["X-Shopify-Webhook-Id"] for request in hub.received}) == 3
    assert len({request.headers["X-Shopify-Event-Id"] for request in hub.received}) == 1
    triggered = hub.received[0].headers["X-Shopify-Triggered-At"]
    assert re.fullmatch(r"2026-11-02T09:00:37\.\d{9}Z", triggered), "Shopify sends more than microseconds"


def test_erp_signs_the_raw_body(erp):
    hub = Hub()
    erp.set_stock("SKU-007", 42)
    erp.deliver(hub.client)

    [request] = hub.received
    assert request.url.path == "/webhooks/erp"
    assert request.headers["X-ERP-Signature"] == (
        "sha256=" + hmac.new(b"erp-secret", request.content, hashlib.sha256).hexdigest())
    assert request.headers["X-ERP-Delivery-Id"]
    assert json.loads(request.content) == {"sku": "SKU-007", "available": 42, "seq": 1}


@pytest.mark.parametrize("make, act, key", [
    (new_shopify, lambda mock: mock.set_stock("SKU-001", 9), "X-Shopify-Webhook-Id"),
    (new_erp, lambda mock: mock.set_stock("SKU-001", 9), "X-ERP-Delivery-Id"),
], ids=["shopify", "erp"])
def test_webhook_is_retried_until_the_hub_accepts_it(make, act, key):
    mock, hub = make(), Hub(status=500)
    act(mock)

    mock.deliver(hub.client)
    mock.deliver(hub.client)
    hub.status = 200
    mock.deliver(hub.client)
    mock.deliver(hub.client)

    assert len(hub.received) == 3
    assert len({request.headers[key] for request in hub.received}) == 1
    assert mock.state()["outbox"] == 0


def test_webhook_waits_while_the_hub_is_unreachable(erp):
    def refuse(request):
        raise httpx.ConnectError("refused")

    erp.set_stock("SKU-001", 9)
    erp.deliver(httpx.Client(transport=httpx.MockTransport(refuse)))

    assert erp.state()["outbox"] == 1


# Token


def test_token_is_issued_for_the_right_secret_only(shopify):
    client = httpx.Client(transport=httpx.MockTransport(shopify.handle), base_url="http://shop")

    answer = sign_in(client).json()
    assert answer["expires_in"] == 86399
    client.headers["X-Shopify-Access-Token"] = answer["access_token"]
    assert data(client, "OrdersCount", filter=ALL_ORDERS) == {"ordersCount": {"count": 0, "precision": "EXACT"}}

    refused = sign_in(client, secret="wrong")
    assert refused.is_client_error
    assert "access_token" not in refused.json()


def test_unknown_and_expired_tokens_get_401(shopify):
    client = shop_client(shopify)
    shopify.expire_tokens()
    assert ask(client, "OrdersCount", filter=ALL_ORDERS).status_code == 401

    client.headers["X-Shopify-Access-Token"] = sign_in(client).json()["access_token"]
    assert ask(client, "OrdersCount", filter=ALL_ORDERS).status_code == 200

    del client.headers["X-Shopify-Access-Token"]
    assert ask(client, "OrdersCount", filter=ALL_ORDERS).status_code == 401


def test_erp_refuses_a_wrong_token(erp):
    client = erp_client(erp, token="wrong")

    assert client.get("/stock").status_code == 401
    assert client.put("/orders/shopify:1001", json=erp_order()).status_code == 401
    assert client.get("/healthz").status_code == 200
    assert erp.state()["orders"] == 0


# Every document in appendix B


def selection(text):
    """The fields a document asks for: {"orders": {"nodes": {...}, "pageInfo": {...}}}."""
    text = re.sub(r"#.*", "", text)
    while "(" in text:
        text = re.sub(r"\([^()]*\)", "", text)
    tokens = iter(re.findall(r"\.\.\.\w+|\w+|[{}]", re.sub(r"@\w+", "", text)))

    def block():
        fields, last = {}, None
        for token in tokens:
            if token == "{":
                fields[last] = block()
            elif token == "}":
                break
            else:
                last = token
                fields[token] = None
        return fields

    definitions = block()

    def expand(fields):
        full = {}
        for name, inner in fields.items():
            if name.startswith("..."):
                full |= expand(definitions["Order"])
            else:
                full[name] = inner and expand(inner)
        return full

    return expand(next(inner for inner in definitions.values() if inner))


def assert_answers(value, asked, where="data"):
    if isinstance(value, list):
        assert value, f"{where} is empty, so its fields were not checked"
        for item in value:
            assert_answers(item, asked, where)
    elif asked is None:
        assert not isinstance(value, dict), where
    else:
        assert value is not None, where
        assert set(value) == set(asked), where
        for name in asked:
            assert_answers(value[name], asked[name], f"{where}.{name}")


DOCUMENTS = {
    "OrdersPage": {"filter": ALL_ORDERS},
    "OrderById": {"id": "gid://shopify/Order/1001"},
    "OrderLines": {"id": "gid://shopify/Order/1001"},
    "OrdersCount": {"filter": ALL_ORDERS},
    "InventoryPage": {"location": LOCATION},
    "Available": {"item": "gid://shopify/InventoryItem/9001", "location": LOCATION},
    "SetAvailable": {"key": "k", "input": {"name": "available", "reason": "correction", "quantities": [
        {"inventoryItemId": "gid://shopify/InventoryItem/9001", "locationId": LOCATION,
         "quantity": -1, "changeFromQuantity": 500}]}},
    "Subscriptions": {},
    "Subscribe": {"topic": "ORDERS_CREATE", "sub": {"uri": "https://hub.example/webhooks/shopify"}},
}


def test_no_document_is_left_out():
    assert set(DOCUMENTS) | {"OrderFields"} == {path.stem for path in GRAPHQL.glob("*.graphql")}


@pytest.mark.parametrize("name", DOCUMENTS)
def test_document_gets_exactly_the_fields_it_asks_for(shopify, name):
    client = shop_client(shopify)
    shopify.place_order({"SKU-001": 1, "SKU-002": 2})
    data(client, "Subscribe", topic="ORDERS_UPDATED", sub={"uri": "https://hub.example/webhooks/shopify"})

    answer = data(client, name, **DOCUMENTS[name])

    if name == "Subscribe":
        assert answer["webhookSubscriptionCreate"].pop("userErrors") == []
        assert answer == {"webhookSubscriptionCreate": {
            "webhookSubscription": {"id": "gid://shopify/WebhookSubscription/2"}}}
    else:
        assert_answers(answer, selection(document(name)))


def test_unknown_document_is_an_error_in_a_200(shopify):
    answer = shop_client(shopify).post("/admin/api/2026-10/graphql.json", json={"query": "query Nope { shop { name } }"})

    assert answer.status_code == 200
    assert answer.json()["errors"]


def test_orders_are_paged_completely(shopify):
    client = shop_client(shopify)
    shopify.place_orders(23, silent=True)

    names, after, pages = [], None, 0
    while True:
        page = data(client, "OrdersPage", filter=ALL_ORDERS, after=after)["orders"]
        names += [node["name"] for node in page["nodes"]]
        pages += 1
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]

    assert names == [f"#{number}" for number in range(1001, 1024)]
    assert pages == 3


def test_orders_can_be_limited_to_a_date_range(shopify):
    client = shop_client(shopify)
    shopify.place_orders(4)
    created = [node["createdAt"] for node in data(client, "OrdersPage", filter=ALL_ORDERS)["orders"]["nodes"]]
    middle = f"created_at:>='{created[1]}' created_at:<'{created[3]}'"

    page = data(client, "OrdersPage", filter=middle)["orders"]

    assert [node["createdAt"] for node in page["nodes"]] == created[1:3]
    assert data(client, "OrdersCount", filter=middle)["ordersCount"]["count"] == 2
    assert ask(client, "OrdersCount", filter="status:open").json()["errors"], "an ignored filter would hide a bug"


def test_long_order_needs_a_second_page_of_lines(shopify):
    client = shop_client(shopify)
    order = shopify.place_order({f"SKU-{n:03d}": 1 for n in range(1, 81)})
    gid = f"gid://shopify/Order/{order}"

    first = data(client, "OrderById", id=gid)["order"]["lineItems"]
    rest = data(client, "OrderLines", id=gid, after=first["pageInfo"]["endCursor"])["order"]["lineItems"]

    assert (len(first["nodes"]), first["pageInfo"]["hasNextPage"]) == (50, True)
    assert (len(rest["nodes"]), rest["pageInfo"]["hasNextPage"]) == (30, False)
    assert len({node["sku"] for node in first["nodes"] + rest["nodes"]}) == 80


def test_missing_order_and_item_are_null(shopify):
    client = shop_client(shopify)

    assert data(client, "OrderById", id="gid://shopify/Order/9") == {"order": None}
    assert data(client, "Available", item="gid://shopify/InventoryItem/1", location=LOCATION) == {"inventoryItem": None}


def test_the_same_subscription_is_refused_twice(shopify):
    client = shop_client(shopify)
    new = {"topic": "ORDERS_CREATE", "sub": {"uri": "https://hub.example/webhooks/shopify"}}

    assert data(client, "Subscribe", **new)["webhookSubscriptionCreate"]["userErrors"] == []
    again = data(client, "Subscribe", **new)["webhookSubscriptionCreate"]
    assert again["webhookSubscription"] is None
    assert again["userErrors"][0]["message"]
    assert len(data(client, "Subscriptions")["webhookSubscriptions"]["nodes"]) == 1


# Two views of one order


def test_webhook_and_graphql_write_the_same_order_differently(shopify):
    client, hub = shop_client(shopify), Hub()
    order = shopify.place_order({"SKU-001": 3, "SKU-002": 2})
    shopify.edit_order(order, {"SKU-001": 1})
    shopify.deliver(hub.client)

    [hook] = [json.loads(r.content) for r in hub.received if r.headers["X-Shopify-Topic"] == "orders/updated"]
    node = data(client, "OrderById", id=f"gid://shopify/Order/{order}")["order"]

    assert (hook["id"], node["legacyResourceId"]) == (order, str(order))
    line = hook["line_items"][0]
    assert (line["sku"], line["quantity"], line["current_quantity"]) == ("SKU-001", 3, 1)
    assert node["lineItems"]["nodes"][0]["currentQuantity"] == 1
    assert hook["created_at"].endswith("-05:00") and node["createdAt"].endswith("Z")
    assert datetime.fromisoformat(hook["created_at"]) == datetime.fromisoformat(node["createdAt"])
    amount = node["currentTotalPriceSet"]["shopMoney"]["amount"]
    assert Decimal(hook["current_total_price"]) == Decimal(amount)
    assert re.fullmatch(r"\d+\.\d\d", hook["current_total_price"])


def test_whole_amounts_differ_between_webhook_and_graphql():
    from mocks.shopify import graphql_money, webhook_money

    assert (webhook_money(Decimal("149")), graphql_money(Decimal("149"))) == ("149.00", "149.0")
    assert (webhook_money(Decimal("41.95")), graphql_money(Decimal("41.95"))) == ("41.95", "41.95")


def test_orders_are_the_same_on_every_run():
    first, second = new_shopify(), new_shopify()
    first.place_orders(30, silent=True)
    second.place_orders(12, silent=True)
    second.place_orders(18, silent=True)

    assert first.state() == second.state()
    pages = [data(shop_client(mock), "OrdersPage", filter=ALL_ORDERS) for mock in (first, second)]
    assert pages[0] == pages[1]


def test_sale_edit_and_cancel_move_shopify_stock(shopify):
    order = shopify.place_order({"SKU-001": 2})
    assert shop_stock(shopify, "SKU-001") == 498
    shopify.edit_order(order, {"SKU-001": 5})
    assert shop_stock(shopify, "SKU-001") == 495
    shopify.edit_order(order, {"SKU-001": 1})
    assert shop_stock(shopify, "SKU-001") == 499
    shopify.cancel_order(order)
    assert shop_stock(shopify, "SKU-001") == 500


# Stock writes


def test_stock_write_is_applied_and_announced(shopify):
    client, hub = shop_client(shopify), Hub()

    assert set_available(client, 5, 42, change_from=500) == []

    assert shop_stock(shopify, "SKU-005") == 42
    shopify.deliver(hub.client)
    [request] = hub.received
    body = json.loads(request.content)
    assert (body["inventory_item_id"], body["location_id"], body["available"]) == (9005, 1, 42)


def test_clock_of_an_answer_is_never_ahead_of_the_webhook(shopify):
    """The hub reads the Date header as a version. Rounded down, the webhook of the same write still wins."""
    client, hub = shop_client(shopify), Hub()
    shopify.set_stock("SKU-001", 400)
    shopify.deliver(hub.client)

    answer = ask(client, "OrdersCount", filter=ALL_ORDERS)

    read = parsedate_to_datetime(answer.headers["Date"])
    triggered = datetime.fromisoformat(hub.received[0].headers["X-Shopify-Triggered-At"][:26] + "+00:00")
    assert 0 < (triggered - read).total_seconds() < 1


@pytest.mark.parametrize("number, quantity, change_from, location, code", [
    (5, 42, 499, LOCATION, "CHANGE_FROM_QUANTITY_STALE"),
    (5, -1, 500, LOCATION, "INVALID_QUANTITY_NEGATIVE"),
    (999, 42, 500, LOCATION, "INVALID_INVENTORY_ITEM"),
    (5, 42, 500, "gid://shopify/Location/2", "INVALID_LOCATION"),
], ids=["stale", "negative", "unknown item", "other location"])
def test_stock_write_is_refused(shopify, number, quantity, change_from, location, code):
    client = shop_client(shopify)

    errors = set_available(client, number, quantity, change_from, location=location)

    assert [error["code"] for error in errors] == [code]
    assert shop_stock(shopify, "SKU-005") == 500
    assert shopify.state()["outbox"] == 0


def test_item_that_is_not_stocked_has_no_level_and_cannot_be_written(shopify):
    client = shop_client(shopify)
    shopify.unstock("SKU-005")

    item = data(client, "Available", item="gid://shopify/InventoryItem/9005", location=LOCATION)["inventoryItem"]
    assert item == {"inventoryLevel": None}
    assert [e["code"] for e in set_available(client, 5, 42, 500)] == ["ITEM_NOT_STOCKED_AT_LOCATION"]


def test_idempotency_key_belongs_to_one_input(shopify):
    client = shop_client(shopify)

    assert set_available(client, 5, 42, 500, key="a") == []
    assert set_available(client, 5, 42, 500, key="a") == [], "a repeat gets the first answer, not a stale error"
    assert shopify.state()["outbox"] == 1
    [error] = set_available(client, 5, 41, 42, key="a")
    assert error["code"] == "IDEMPOTENCY_KEY_PARAMETER_MISMATCH"
    assert shop_stock(shopify, "SKU-005") == 42


# Faults


def test_throttling_is_a_200_with_cost_figures(shopify):
    client = shop_client(shopify)
    client.post("/_mock/faults", json={"throttle": 1})

    throttled = ask(client, "OrdersCount", filter=ALL_ORDERS)

    assert throttled.status_code == 200
    assert "data" not in throttled.json()
    assert throttled.json()["errors"][0]["extensions"]["code"] == "THROTTLED"
    cost = throttled.json()["extensions"]["cost"]
    assert (cost["requestedQueryCost"], cost["throttleStatus"]["currentlyAvailable"],
            cost["throttleStatus"]["restoreRate"]) == (112, 12, 100)
    after = ask(client, "OrdersCount", filter=ALL_ORDERS).json()
    assert after["data"]["ordersCount"]["count"] == 0
    assert after["extensions"]["cost"]["requestedQueryCost"] <= 1000


def test_webhooks_can_be_repeated_held_and_dropped(shopify):
    client, hub = shop_client(shopify), Hub()

    client.post("/_mock/faults", json={"duplicate": 5})
    shopify.set_stock("SKU-001", 1)
    shopify.deliver(hub.client)
    assert len(hub.received) == 5
    assert len({request.headers["X-Shopify-Webhook-Id"] for request in hub.received}) == 1

    hub.received.clear()
    client.post("/_mock/faults", json={"duplicate": 1, "hold": True})
    shopify.set_stock("SKU-001", 2)
    shopify.deliver(hub.client)
    assert (hub.received, shopify.state()["outbox"]) == ([], 1)
    client.post("/_mock/faults", json={"hold": False})
    shopify.deliver(hub.client)
    assert len(hub.received) == 1

    hub.received.clear()
    client.post("/_mock/faults", json={"drop": 1})
    shopify.place_order({"SKU-001": 1})
    shopify.deliver(hub.client)
    assert hub.topics() == ["inventory_levels/update"], "the order's own webhook goes first, so it is the one lost"


def test_silent_changes_send_no_webhooks(shopify):
    client = shop_client(shopify)

    client.post("/_mock/orders", json={"count": 3, "silent": True})
    client.post("/_mock/stock", json={"sku": "SKU-005", "available": 3, "silent": True})

    state = client.get("/_mock/state").json()
    assert (state["orders"], state["stock"]["SKU-005"], state["outbox"]) == (3, 3, 0)
    client.post("/_mock/orders", json={"count": 1})
    assert client.get("/_mock/state").json()["outbox"] >= 2


# ERP


def erp_order(units=None, order_id=1001, **changes):
    lines = [{"sku": sku, "quantity": n, "price": "10"} for sku, n in (units or {"SKU-005": 3}).items()]
    return {"id": order_id, "name": f"#{order_id}", "created_at": "2026-11-02T09:00:37Z", "cancelled": False,
            "email": "buyer@example.com", "currency": "USD", "total": "30", "lines": lines} | changes


def put(client, order, key):
    return client.put(f"/orders/shopify:{order['id']}", json=order, headers={"Idempotency-Key": key})


def test_put_creates_then_replaces_and_reserves_the_difference(erp):
    client = erp_client(erp)

    created = put(client, erp_order({"SKU-005": 3}), "a")
    assert created.status_code == 201
    assert created.json() == {"erp_id": "SO10001", "created": True, "stock": {"SKU-005": {"available": 497, "seq": 1}}}

    replaced = put(client, erp_order({"SKU-005": 1, "SKU-006": 2}), "b")
    assert replaced.status_code == 200
    assert replaced.json() == {"erp_id": "SO10001", "created": False, "stock": {
        "SKU-005": {"available": 499, "seq": 2}, "SKU-006": {"available": 498, "seq": 3}}}

    cancelled = put(client, erp_order({"SKU-005": 1, "SKU-006": 2}, cancelled=True), "c")
    assert {sku: stock["available"] for sku, stock in cancelled.json()["stock"].items()} == {
        "SKU-005": 500, "SKU-006": 500}
    assert (erp.state()["orders"], erp.state()["writes"]) == (1, 3)


def test_put_with_the_same_key_writes_once(erp):
    client = erp_client(erp)

    first, second = (put(client, erp_order(), "a") for _ in range(2))

    assert (first.status_code, first.json()) == (second.status_code, second.json())
    assert (erp.state()["writes"], erp.state()["stock"]["SKU-005"]) == (1, 497)
    assert put(client, erp_order({"SKU-005": 9}), "a").status_code == 422


def test_put_with_an_unknown_sku_changes_nothing(erp):
    answer = put(erp_client(erp), erp_order({"SKU-005": 1, "NEW-1": 1}), "a")

    assert (answer.status_code, answer.json()) == (422, {"code": "unknown_sku", "sku": "NEW-1"})
    state = erp.state()
    assert (state["orders"], state["writes"], state["stock"]["SKU-005"], state["outbox"]) == (0, 0, 500, 0)


def test_erp_orders_are_paged_and_filtered(erp):
    client = erp_client(erp)
    for n in range(1, 121):
        put(client, erp_order(order_id=1000 + n, created_at=f"2026-11-{1 + n // 60:02d}T10:{n % 60:02d}:00Z"), str(n))

    first = client.get("/orders", params={"created_from": "2026-11-01T00:00:00Z"}).json()
    rest = client.get("/orders", params={"created_from": "2026-11-01T00:00:00Z", "after": first["next"]}).json()
    assert (len(first["orders"]), len(rest["orders"]), rest["next"]) == (100, 20, None)
    assert first["orders"][0] == {"external_id": "shopify:1001",
                                  "order": erp_order(order_id=1001, created_at="2026-11-01T10:01:00Z")}

    later = client.get("/orders", params={"created_from": "2026-11-02T10:30:00Z"}).json()
    assert [row["external_id"] for row in later["orders"]] == [f"shopify:{n}" for n in range(1090, 1121)]


def test_erp_stock_list_and_counter(erp):
    client = erp_client(erp)
    client.post("/_mock/stock", json={"sku": "SKU-002", "available": 700})
    client.post("/_mock/stock", json={"sku": "SKU-001", "available": 600})

    stock = {row["sku"]: (row["available"], row["seq"]) for row in client.get("/stock").json()["stock"]}

    assert len(stock) == 80
    assert (stock["SKU-001"], stock["SKU-002"], stock["SKU-003"]) == ((600, 2), (700, 1), (500, 0))


def test_orders_can_be_changed_behind_the_hubs_back(erp):
    client = erp_client(erp)
    put(client, erp_order(order_id=1010), "a")
    put(client, erp_order(order_id=1040), "b")
    before = erp.state()

    assert client.delete("/_mock/orders/shopify:1010").is_success
    assert client.patch("/_mock/orders/shopify:1040", json={"total": "1"}).is_success
    assert client.delete("/_mock/orders/shopify:9").status_code == 404

    [row] = client.get("/orders", params={"created_from": "2026-11-01T00:00:00Z"}).json()["orders"]
    assert (row["external_id"], row["order"]["total"]) == ("shopify:1040", "1")
    after = erp.state()
    assert (after["stock"], after["writes"], after["outbox"]) == (before["stock"], before["writes"], before["outbox"])


# The pages for the video


def test_shop_page_lists_the_newest_orders_first(shopify):
    client = shop_client(shopify)
    shopify.place_order({"SKU-001": 2, "SKU-002": 1})
    cancelled = shopify.place_order({"SKU-003": 1})
    shopify.cancel_order(cancelled)

    assert client.get("/").headers["Content-Type"].startswith("text/html")
    assert client.get("/app.css").text == (ROOT / "hub" / "web" / "app.css").read_text()
    assert "fetch" in client.get("/page.js").text
    listed = client.get("/_mock/orders").json()
    assert (listed["title"], listed["count"]) == ("Shopify", 2)
    assert listed["columns"] == ["Order", "Placed", "Units", "Total"]
    assert [row[0] for row in listed["rows"]] == ["#1002", "#1001"]
    assert listed["rows"][0][2:] == ["Cancelled", listed["rows"][0][3]]
    assert listed["rows"][1][2] == 3


def test_erp_page_lists_the_newest_orders_first(erp):
    client = erp_client(erp)
    put(client, erp_order(order_id=1001), "a")
    put(client, erp_order({"SKU-001": 2}, order_id=1002, total="1490.5"), "b")

    assert client.get("/").headers["Content-Type"].startswith("text/html")
    listed = client.get("/_mock/orders").json()
    assert (listed["title"], listed["count"]) == ("ERP", 2)
    assert listed["columns"] == ["Number", "Shopify order", "Units", "Total"]
    assert listed["rows"] == [["SO10002", "#1002", 2, "USD 1,490.50"], ["SO10001", "#1001", 3, "USD 30.00"]]


# State across a restart


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running(module, env):
    """The mock as Compose runs it, in a process that is killed at the end."""
    port = free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "--factory", f"mocks.{module}:create_app",
         "--port", str(port), "--no-date-header", "--log-level", "warning"],
        cwd=ROOT, env={**os.environ, **env})
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            deadline = time.monotonic() + 20
            while True:
                try:
                    if client.get("/healthz").is_success:
                        break
                except httpx.TransportError:
                    assert process.poll() is None and time.monotonic() < deadline, f"{module} did not start"
                    time.sleep(0.05)
            yield client
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait()


def wait_for(check):
    deadline = time.monotonic() + 15
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_shopify_keeps_its_state_when_it_is_killed(tmp_path):
    env = {"STATE_FILE": str(tmp_path / "shopify.db"), "HUB_URL": f"http://127.0.0.1:{free_port()}",
           "SHOPIFY_CLIENT_ID": "app", "SHOPIFY_CLIENT_SECRET": "shop-secret", "SHOPIFY_LOCATION_ID": "1"}

    with running("shopify", env) as client:
        token = sign_in(client).json()["access_token"]
        client.post("/_mock/orders", json={"count": 5})
        client.post("/_mock/faults", json={"throttle": 1})
        before = client.get("/_mock/state")
        assert len(before.headers.get_list("date")) == 1, "uvicorn must not add its own clock"
    with running("shopify", env) as client:
        assert client.get("/_mock/state").json() == before.json()
        assert client.get("/_mock/state").headers["date"] == before.headers["date"]
        client.headers["X-Shopify-Access-Token"] = token
        assert ask(client, "OrdersCount", filter=ALL_ORDERS).json()["errors"][0]["extensions"]["code"] == "THROTTLED"
        assert data(client, "OrdersCount", filter=ALL_ORDERS)["ordersCount"]["count"] == 5
        assert client.post("/_mock/orders", json={"count": 1}).json() == {"orders": [1006]}


def test_erp_keeps_its_state_when_it_is_killed_and_then_delivers(tmp_path):
    shop_port = free_port()
    env = {"STATE_FILE": str(tmp_path / "erp.db"), "HUB_URL": f"http://127.0.0.1:{shop_port}",
           "ERP_TOKEN": "erp-token", "ERP_WEBHOOK_SECRET": "erp-secret"}

    with running("erp", env) as client:
        client.headers["Authorization"] = "Bearer erp-token"
        assert put(client, erp_order(), "a").status_code == 201
        before = client.get("/_mock/state").json()
        assert (before["orders"], before["outbox"]) == (1, 1)
    with running("erp", env) as client:
        client.headers["Authorization"] = "Bearer erp-token"
        assert client.get("/_mock/state").json() == before
        assert put(client, erp_order(), "a").status_code == 201, "the key is remembered too"
        assert client.get("/_mock/state").json()["writes"] == 1

        received = []
        with listening(shop_port, received):
            wait_for(lambda: client.get("/_mock/state").json()["outbox"] == 0)
        assert received == [{"sku": "SKU-005", "available": 497, "seq": 1}]


@contextmanager
def listening(port, received):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
