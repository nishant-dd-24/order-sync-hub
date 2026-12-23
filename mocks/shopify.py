"""A Shopify that follows the real rules the hub depends on."""

import base64
import hashlib
import hmac
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
from random import Random
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
from fastapi import FastAPI

from mocks.common import SHOWN, SKUS, UNITS, Mock, serve

SHOP_TIME = timezone(timedelta(hours=-5))
SECOND = 1_000_000  # the clock counts microseconds
OPENING = int(datetime(2026, 11, 2, 9, tzinfo=UTC).timestamp()) * SECOND

PRICES = {sku: Decimal(Random(sku).randint(5, 150)) + Decimal(Random(sku).choice(["0", "0.50", "0.95", "0.99"]))
          for sku in SKUS}


class GraphQLError(Exception):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def webhook_money(amount: Decimal) -> str:
    return f"{amount:.2f}"


def graphql_money(amount: Decimal) -> str:
    return str(float(amount))


def webhook_time(moment: int | None) -> str | None:
    return moment and datetime.fromtimestamp(moment // SECOND, SHOP_TIME).isoformat()


def graphql_time(moment: int | None) -> str | None:
    return moment and datetime.fromtimestamp(moment // SECOND, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def number_of(gid: str) -> int:
    return int(gid.rsplit("/", 1)[1])


def page_size(document: str, field: str) -> int:
    return int(re.search(rf"\b{field}\(first: (\d+)", document)[1])


def page(rows: list, size: int, cursor) -> dict:
    """A connection. rows holds one row more than the page if there is a next page."""
    shown = rows[:size]
    return {"nodes": shown, "pageInfo": {"hasNextPage": len(rows) > size,
                                         "endCursor": str(cursor(shown[-1])) if shown else None}}


def total(lines: list[dict]) -> Decimal:
    return sum((line["current_quantity"] * Decimal(line["price"]) for line in lines), Decimal(0))


class Shopify(Mock):
    webhook_path = "/webhooks/shopify"
    facts = {"clock": OPENING, "duplicate": 1, "hold": 0, "drop": 0, "throttle": 0}
    tables = [
        """create table orders (id integer primary key, created_at integer not null, updated_at integer not null,
                                cancelled_at integer, email text, lines text not null)""",
        "create table items (id integer primary key, sku text not null, available integer)",  # null: not stocked
        "create table tokens (token text primary key, expires_at real not null)",
        "create table idempotency_keys (key text primary key, input text not null, errors text not null)",
        "create table subscriptions (id integer primary key, topic text not null, uri text not null, unique (topic, uri))",
    ]

    def __init__(self, state: str, hub_url: str, client_id: str, client_secret: str, location_id: int = 1):
        self.client_id = client_id
        self.client_secret = client_secret
        self.location_id = location_id
        super().__init__(state, hub_url)

    def fill(self) -> None:
        self.db.executemany("insert into items values (?, ?, ?)",
                            [(9000 + number, sku, UNITS) for number, sku in enumerate(SKUS, 1)])

    def state(self) -> dict:
        with self.change() as db:
            return {
                "orders": db.execute("select count(*) from orders").fetchone()[0],
                "stock": {row["sku"]: row["available"] for row in db.execute("select * from items order by id")},
                "outbox": db.execute("select count(*) from outbox").fetchone()[0],
            }

    def newest_orders(self) -> dict:
        with self.change() as db:
            orders = db.execute("select * from orders order by id desc limit ?", (SHOWN,)).fetchall()
            rows = []
            for order in orders:
                lines = json.loads(order["lines"])
                rows.append([
                    f"#{order['id']}", datetime.fromtimestamp(order["created_at"] // SECOND, SHOP_TIME).strftime("%d %b %H:%M"),
                    "Cancelled" if order["cancelled_at"] else sum(line["current_quantity"] for line in lines),
                    f"USD {total(lines):,.2f}"])
            return {"title": "Shopify", "count": self.state()["orders"],
                    "columns": ["Order", "Placed", "Units", "Total"], "rows": rows}

    # What people do in the shop

    def place_orders(self, count: int, silent: bool = False) -> list[int]:
        with self.change():
            return [self.place_order(silent=silent) for _ in range(count)]

    def place_order(self, units: dict[str, int] | None = None, silent: bool = False) -> int:
        """Place an order for these units, or for a few that depend only on the order's number."""
        with self.change() as db:
            now = self._tick()
            number = db.execute("select coalesce(max(id), 1000) + 1 from orders").fetchone()[0]
            choice = Random(number)
            units = units or {sku: choice.randint(1, 3) for sku in choice.sample(SKUS, choice.randint(1, 3))}
            lines = [self._line(sku, quantity) for sku, quantity in units.items()]
            email = None if number % 25 == 0 else f"buyer{number}@example.com"
            db.execute("insert into orders values (?, ?, ?, null, ?, ?)", (number, now, now, email, json.dumps(lines)))
            self._changed(number, "orders/create", {sku: -quantity for sku, quantity in units.items()}, now, silent)
            return number

    def edit_order(self, number: int, units: dict[str, int], silent: bool = False) -> None:
        """Set how many units of these SKUs the order still has. Removed units stay in `quantity`, as in Shopify."""
        with self.change() as db:
            now = self._tick()
            lines = json.loads(self._order(number)["lines"])
            moves = {}
            for sku, wanted in units.items():
                line = next((line for line in lines if line["sku"] == sku), None)
                if line is None:
                    line = self._line(sku, 0)
                    lines.append(line)
                more = wanted - line["current_quantity"]
                line["current_quantity"] = wanted
                line["quantity"] += max(more, 0)
                moves[sku] = -more
            db.execute("update orders set lines = ?, updated_at = ? where id = ?", (json.dumps(lines), now, number))
            self._changed(number, "orders/updated", moves, now, silent)

    def cancel_order(self, number: int, silent: bool = False) -> None:
        with self.change() as db:
            now = self._tick()
            moves = {line["sku"]: line["current_quantity"] for line in json.loads(self._order(number)["lines"])}
            db.execute("update orders set cancelled_at = ?, updated_at = ? where id = ?", (now, now, number))
            self._changed(number, "orders/cancelled", moves, now, silent)

    def units(self, number: int) -> dict[str, int]:
        with self.lock:
            return {line["sku"]: line["current_quantity"] for line in json.loads(self._order(number)["lines"])}

    def set_stock(self, sku: str, available: int, silent: bool = False) -> None:
        with self.change() as db:
            now = self._tick()
            db.execute("update items set available = ? where sku = ?", (available, sku))
            self._stock_webhook(sku, now, str(uuid4()), silent)

    def unstock(self, sku: str) -> None:
        with self.change() as db:
            db.execute("update items set available = null where sku = ?", (sku,))

    def expire_tokens(self) -> None:
        with self.change() as db:
            db.execute("delete from tokens")

    def _line(self, sku: str, quantity: int) -> dict:
        return {"sku": sku, "quantity": quantity, "current_quantity": quantity, "price": str(PRICES.get(sku, 10))}

    def _order(self, number: int):
        return self.db.execute("select * from orders where id = ?", (number,)).fetchone()

    def _tick(self) -> int:
        """Every action takes 37 seconds and a random fraction, so no two happen at the same microsecond."""
        second = self.fact("clock") // SECOND + 37
        now = second * SECOND + Random(second).randrange(1, SECOND)
        self.remember("clock", now)
        return now

    # Webhooks

    def deliver(self, client: httpx.Client) -> bool:
        with self.lock:
            held = self.fact("hold")
        return True if held else super().deliver(client)

    def _changed(self, number: int, topic: str, moves: dict[str, int], now: int, silent: bool) -> None:
        """Announce the order first, then the stock it moved."""
        event = str(uuid4())
        self._webhook(topic, self._order_body(number), now, event, silent)
        for sku, units in moves.items():
            self.db.execute("update items set available = available + ? where sku = ?", (units, sku))
            if units:
                self._stock_webhook(sku, now, event, silent)

    def _order_body(self, number: int) -> dict:
        order = self._order(number)
        lines = json.loads(order["lines"])
        return {
            "id": number, "admin_graphql_api_id": f"gid://shopify/Order/{number}", "name": f"#{number}",
            "created_at": webhook_time(order["created_at"]), "updated_at": webhook_time(order["updated_at"]),
            "cancelled_at": webhook_time(order["cancelled_at"]), "email": order["email"], "currency": "USD",
            "current_total_price": webhook_money(total(lines)),
            "customer": {"first_name": "Buyer", "last_name": str(number), "phone": "+12025550100"},
            "shipping_address": {"address1": f"{number} Example Street", "city": "Springfield"},
            "line_items": [{"id": number * 1000 + position, "sku": line["sku"], "quantity": line["quantity"],
                            "current_quantity": line["current_quantity"], "price": webhook_money(Decimal(line["price"]))}
                           for position, line in enumerate(lines, 1)],
        }

    def _stock_webhook(self, sku: str, now: int, event: str, silent: bool) -> None:
        item = self.db.execute("select * from items where sku = ?", (sku,)).fetchone()
        if item and item["available"] is not None:
            self._webhook("inventory_levels/update", {
                "inventory_item_id": item["id"], "location_id": self.location_id, "available": item["available"],
                "updated_at": webhook_time(now)}, now, event, silent)

    def _webhook(self, topic: str, content: dict, now: int, event: str, silent: bool) -> None:
        if silent:
            return
        if drop := self.fact("drop"):
            self.remember("drop", drop - 1)
            return
        body = json.dumps(content).encode()
        moment = datetime.fromtimestamp(now // SECOND, UTC).strftime("%Y-%m-%dT%H:%M:%S")
        self.announce({
            "X-Shopify-Topic": topic,
            "X-Shopify-Hmac-Sha256": base64.b64encode(
                hmac.new(self.client_secret.encode(), body, hashlib.sha256).digest()).decode(),
            "X-Shopify-Webhook-Id": str(uuid4()),
            "X-Shopify-Event-Id": event,
            "X-Shopify-Triggered-At": f"{moment}.{now % SECOND:06d}789Z",
        }, body, times=self.fact("duplicate"))

    # HTTP

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.change():
            answer = super().handle(request)
            answer.headers["Date"] = format_datetime(
                datetime.fromtimestamp(self.fact("clock") // SECOND, UTC), usegmt=True)
            return answer

    def answer(self, method: str, path: str, request: httpx.Request) -> httpx.Response:
        match method, path:
            case "POST", "/admin/oauth/access_token":
                return self._sign_in(parse_qs(request.content.decode()))
            case "POST", "/admin/api/2026-10/graphql.json":
                return self._graphql(request)
            case "POST", "/_mock/orders":
                wanted = json.loads(request.content)
                return httpx.Response(200, json={
                    "orders": self.place_orders(wanted.get("count", 1), wanted.get("silent", False))})
            case "POST", "/_mock/stock":
                self.set_stock(**json.loads(request.content))
                return httpx.Response(200, json={})
            case "POST", "/_mock/faults":
                for name, value in json.loads(request.content).items():
                    self.remember(name, int(value))
                return httpx.Response(200, json={})
        return httpx.Response(404, json={"errors": "Not Found"})

    def _sign_in(self, form: dict[str, list[str]]) -> httpx.Response:
        if form != {"grant_type": ["client_credentials"], "client_id": [self.client_id],
                    "client_secret": [self.client_secret]}:
            return httpx.Response(401, json={"error": "invalid_client"})
        token = f"mock-{uuid4().hex}"
        self.db.execute("insert into tokens values (?, ?)", (token, time.time() + 86399))
        return httpx.Response(200, json={"access_token": token, "expires_in": 86399})

    def _graphql(self, request: httpx.Request) -> httpx.Response:
        token = request.headers.get("X-Shopify-Access-Token")
        if not self.db.execute("select 1 from tokens where token = ? and expires_at > ?", (token, time.time())).fetchone():
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        if throttle := self.fact("throttle"):
            self.remember("throttle", throttle - 1)
            return httpx.Response(200, json={
                "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}], **self._cost(available=12)})
        asked = json.loads(request.content)
        document, variables = asked["query"], asked.get("variables") or {}
        name = re.search(r"\b(?:query|mutation)\s+(\w+)", document)[1]
        try:
            if name not in self.operations:
                raise GraphQLError(f"This mock does not know the operation {name}")
            return httpx.Response(200, json={
                "data": self.operations[name](self, variables, document), **self._cost(available=1988)})
        except GraphQLError as error:
            extensions = {"extensions": {"code": error.code}} if error.code else {}
            return httpx.Response(200, json={"errors": [{"message": str(error), **extensions}]})

    def _cost(self, available: int) -> dict:
        return {"extensions": {"cost": {"requestedQueryCost": 112, "actualQueryCost": 12 if available > 112 else None,
                                        "throttleStatus": {"maximumAvailable": 2000, "currentlyAvailable": available,
                                                           "restoreRate": 100}}}}

    # The documents of appendix B

    def _orders_page(self, variables: dict, document: str) -> dict:
        size = page_size(document, "orders")
        condition, moments = self._created(variables["filter"])
        rows = self.db.execute(f"select * from orders where {condition} and id > ? order by id limit ?",
                               (*moments, int(variables.get("after") or 0), size + 1)).fetchall()
        orders = page(rows, size, lambda row: row["id"])
        return {"orders": orders | {"nodes": [self._order_node(row, document) for row in orders["nodes"]]}}

    def _order_by_id(self, variables: dict, document: str) -> dict:
        row = self._order(number_of(variables["id"]))
        return {"order": row and self._order_node(row, document)}

    def _order_lines(self, variables: dict, document: str) -> dict:
        row = self._order(number_of(variables["id"]))
        return {"order": row and {"lineItems": self._line_items(row, document, int(variables.get("after") or 0))}}

    def _orders_count(self, variables: dict, document: str) -> dict:
        condition, moments = self._created(variables["filter"])
        count = self.db.execute(f"select count(*) from orders where {condition}", moments).fetchone()[0]
        return {"ordersCount": {"count": count, "precision": "EXACT"}}

    def _created(self, search: str) -> tuple[str, list[int]]:
        """SQL for created_at:>='…' and the like. Shopify compares whole seconds."""
        conditions, moments = ["true"], []
        for operator, moment in re.findall(r"created_at:(>=|<=|>|<)'([^']+)'", search):
            conditions.append(f"created_at / {SECOND} {operator} ?")
            moments.append(int(datetime.fromisoformat(moment).timestamp()))
        rest = re.sub(r"created_at:(>=|<=|>|<)'([^']+)'|\bAND\b", "", search)
        if rest.strip() or not moments:
            raise GraphQLError(f"This mock cannot search for {search}")
        return " and ".join(conditions), moments

    def _order_node(self, row, document: str) -> dict:
        return {
            "legacyResourceId": str(row["id"]), "name": f"#{row['id']}",
            "createdAt": graphql_time(row["created_at"]), "updatedAt": graphql_time(row["updated_at"]),
            "cancelledAt": graphql_time(row["cancelled_at"]), "email": row["email"], "currencyCode": "USD",
            "currentTotalPriceSet": {"shopMoney": {"amount": graphql_money(total(json.loads(row["lines"])))}},
            "lineItems": self._line_items(row, document, 0),
        }

    def _line_items(self, row, document: str, after: int) -> dict:
        size = page_size(document, "lineItems")
        lines = list(enumerate(json.loads(row["lines"]), 1))[after:after + size + 1]
        items = page(lines, size, lambda line: line[0])
        return items | {"nodes": [
            {"sku": line["sku"], "currentQuantity": line["current_quantity"],
             "originalUnitPriceSet": {"shopMoney": {"amount": graphql_money(Decimal(line["price"]))}}}
            for _, line in items["nodes"]]}

    def _inventory_page(self, variables: dict, document: str) -> dict:
        size = page_size(document, "inventoryItems")
        rows = self.db.execute("select * from items where id > ? order by id limit ?",
                               (int(variables.get("after") or 0), size + 1)).fetchall()
        items = page(rows, size, lambda row: row["id"])
        return {"inventoryItems": items | {"nodes": [
            {"legacyResourceId": str(row["id"]), "sku": row["sku"], "tracked": True,
             "inventoryLevel": self._level(row, variables["location"])} for row in items["nodes"]]}}

    def _available(self, variables: dict, document: str) -> dict:
        row = self._item(variables["item"])
        return {"inventoryItem": row and {"inventoryLevel": self._level(row, variables["location"])}}

    def _item(self, gid: str):
        return self.db.execute("select * from items where id = ?", (number_of(gid),)).fetchone()

    def _level(self, row, location: str) -> dict | None:
        if row["available"] is None or number_of(location) != self.location_id:
            return None
        return {"quantities": [{"name": "available", "quantity": row["available"]}]}

    def _set_available(self, variables: dict, document: str) -> dict:
        key, wanted = variables["key"], json.dumps(variables["input"], sort_keys=True)
        known = self.db.execute("select * from idempotency_keys where key = ?", (key,)).fetchone()
        if known and known["input"] != wanted:
            errors = [{"code": "IDEMPOTENCY_KEY_PARAMETER_MISMATCH", "field": None,
                       "message": "This idempotency key was used with other input."}]
        elif known:
            errors = json.loads(known["errors"])
        else:
            errors = self._write_stock(variables["input"])
            self.db.execute("insert into idempotency_keys values (?, ?, ?)", (key, wanted, json.dumps(errors)))
        return {"inventorySetQuantities": {"userErrors": errors}}

    def _write_stock(self, wanted: dict) -> list[dict]:
        if wanted["name"] != "available" or wanted["reason"] != "correction":
            raise GraphQLError("This mock only corrects the available quantity")
        errors = [{"code": code, "field": ["input", "quantities", str(position), field], "message": message}
                  for position, line in enumerate(wanted["quantities"])
                  for code, field, message in self._why_not(line)]
        if errors:
            return errors
        changed = [line for line in wanted["quantities"] if line["quantity"] != line["changeFromQuantity"]]
        if changed:
            now, event = self._tick(), str(uuid4())
            for line in changed:
                item = self._item(line["inventoryItemId"])
                self.db.execute("update items set available = ? where id = ?", (line["quantity"], item["id"]))
                self._stock_webhook(item["sku"], now, event, silent=False)
        return []

    def _why_not(self, line: dict) -> list[tuple[str, str, str]]:
        item = self._item(line["inventoryItemId"])
        if item is None:
            return [("INVALID_INVENTORY_ITEM", "inventoryItemId", "The inventory item could not be found.")]
        if number_of(line["locationId"]) != self.location_id:
            return [("INVALID_LOCATION", "locationId", "The location could not be found.")]
        if item["available"] is None:
            return [("ITEM_NOT_STOCKED_AT_LOCATION", "locationId", "The item is not stocked at the location.")]
        if line["quantity"] < 0:
            return [("INVALID_QUANTITY_NEGATIVE", "quantity", "The quantity can't be negative.")]
        if line["changeFromQuantity"] != item["available"]:
            return [("CHANGE_FROM_QUANTITY_STALE", "changeFromQuantity", "The quantity has changed since it was read.")]
        return []

    def _subscriptions(self, variables: dict, document: str) -> dict:
        return {"webhookSubscriptions": {"nodes": [
            {"id": f"gid://shopify/WebhookSubscription/{row['id']}", "topic": row["topic"], "uri": row["uri"]}
            for row in self.db.execute("select * from subscriptions order by id")]}}

    def _subscribe(self, variables: dict, document: str) -> dict:
        added = self.db.execute("insert into subscriptions (topic, uri) values (?, ?) on conflict do nothing returning id",
                                (variables["topic"], variables["sub"]["uri"])).fetchone()
        return {"webhookSubscriptionCreate": {
            "webhookSubscription": added and {"id": f"gid://shopify/WebhookSubscription/{added['id']}"},
            "userErrors": [] if added else [{"field": ["webhookSubscription", "uri"],
                                             "message": "Address for this topic has already been taken"}]}}

    operations = {
        "OrdersPage": _orders_page, "OrderById": _order_by_id, "OrderLines": _order_lines,
        "OrdersCount": _orders_count, "InventoryPage": _inventory_page, "Available": _available,
        "SetAvailable": _set_available, "Subscriptions": _subscriptions, "Subscribe": _subscribe,
    }


def create_app() -> FastAPI:
    return serve(Shopify(
        os.environ["STATE_FILE"], os.environ["HUB_URL"], client_id=os.environ["SHOPIFY_CLIENT_ID"],
        client_secret=os.environ["SHOPIFY_CLIENT_SECRET"], location_id=int(os.environ["SHOPIFY_LOCATION_ID"])))
