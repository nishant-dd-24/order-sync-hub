"""The two systems the hub talks to. Every failure is raised as Retry, Park or Settle."""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock

import httpx

from hub import errors, orders

TIMEOUT = httpx.Timeout(15, connect=5)
TOPICS = ("ORDERS_CREATE", "ORDERS_UPDATED", "ORDERS_CANCELLED", "INVENTORY_LEVELS_UPDATE")
PATIENCE = 5  # how often a long read waits before it gives up
GRAPHQL_PATH = "/admin/api/2026-10/graphql.json"


def _load_documents() -> dict[str, str]:
    texts = {path.stem: path.read_text() for path in (Path(__file__).parent / "graphql").glob("*.graphql")}
    return {name: text + texts["OrderFields"] if "...OrderFields" in text else text for name, text in texts.items()}


DOCUMENTS = _load_documents()


class Shopify:
    def __init__(self, settings, http: httpx.Client):
        self.settings = settings
        self.http = http
        self.location = f"gid://shopify/Location/{settings.shopify_location_id}"
        self._token = None
        self._renew_at = 0.0
        self._token_lock = Lock()

    def ping(self) -> None:
        self.count_orders(f"created_at:>='{self.settings.orders_since}T00:00:00Z'")

    def order(self, number: int) -> tuple[dict | None, int]:
        """The order as it is now, or None if it is gone, and the version of this read."""
        data, version = self._ask("OrderById", id=f"gid://shopify/Order/{number}")
        node = data["order"]
        return node and orders.from_graphql(node, self._lines(node, self._ask)), version

    def orders(self, search: str):
        """Yield every order found, oldest first, with the version of the read."""
        after = None
        while True:
            data, version = self._ask_patiently("OrdersPage", filter=search, after=after)
            for node in data["orders"]["nodes"]:
                yield orders.from_graphql(node, self._lines(node, self._ask_patiently)), version
            page = data["orders"]["pageInfo"]
            if not page["hasNextPage"]:
                return
            after = page["endCursor"]

    def count_orders(self, search: str) -> int:
        data, _ = self._ask("OrdersCount", filter=search)
        return data["ordersCount"]["count"]

    def _lines(self, node: dict, ask) -> list[dict]:
        lines, page = list(node["lineItems"]["nodes"]), node["lineItems"]["pageInfo"]
        while page["hasNextPage"]:
            data, _ = ask("OrderLines", id=f"gid://shopify/Order/{node['legacyResourceId']}",
                          after=page["endCursor"])
            if data["order"] is None:
                raise errors.Retry("shopify_unavailable", "The order disappeared while its lines were read")
            lines += data["order"]["lineItems"]["nodes"]
            page = data["order"]["lineItems"]["pageInfo"]
        return lines

    def inventory(self):
        """Yield every tracked item with a SKU: SKU, item ID, available (None if not stocked), version."""
        after = None
        while True:
            data, version = self._ask_patiently("InventoryPage", location=self.location, after=after)
            for node in data["inventoryItems"]["nodes"]:
                if node["sku"] and node["tracked"]:
                    yield node["sku"], int(node["legacyResourceId"]), _available(node), version
            page = data["inventoryItems"]["pageInfo"]
            if not page["hasNextPage"]:
                return
            after = page["endCursor"]

    def available(self, item: int) -> tuple[int, int]:
        """What the shop shows for this item, and the version of this read."""
        data, version = self._ask("Available", item=f"gid://shopify/InventoryItem/{item}", location=self.location)
        available = data["inventoryItem"] and _available(data["inventoryItem"])
        if available is None:
            raise errors.Park("not_stocked", f"Item {item} is not stocked at the location")
        return available, version

    def set_available(self, item: int, quantity: int, change_from: int, key: str) -> int:
        """Write a figure, unless it has moved since it was read. Return the version of the write."""
        data, version = self._ask("SetAvailable", key=key, input={
            "name": "available", "reason": "correction",
            "quantities": [{"inventoryItemId": f"gid://shopify/InventoryItem/{item}", "locationId": self.location,
                            "quantity": quantity, "changeFromQuantity": change_from}]})
        for error in data["inventorySetQuantities"]["userErrors"]:
            raise errors.from_code(error["code"], error["message"])
        return version

    def subscribe(self, url: str) -> list[str]:
        """Create the webhook subscriptions that are missing for this address. Return their topics."""
        data, _ = self._ask("Subscriptions")
        present = {node["topic"] for node in data["webhookSubscriptions"]["nodes"] if node["uri"] == url}
        missing = [topic for topic in TOPICS if topic not in present]
        for topic in missing:
            data, _ = self._ask("Subscribe", topic=topic, sub={"uri": url})
            for error in data["webhookSubscriptionCreate"]["userErrors"]:
                raise errors.Park("validation", f"{topic}: {error['message']}")
        return missing

    def _ask_patiently(self, name: str, **variables) -> tuple[dict, int]:
        """For long reads. No event stands behind them that could be tried again later."""
        for _ in range(PATIENCE):
            try:
                return self._ask(name, **variables)
            except errors.Retry as error:
                time.sleep(max(error.wait, 1))
        return self._ask(name, **variables)

    def _ask(self, name: str, **variables) -> tuple[dict, int]:
        """Send a document. Return its data and the version: Shopify's clock, in whole seconds rounded down."""
        token = self._access_token()
        answer = self._post(name, variables, token)
        if answer.status_code == 401:
            answer = self._post(name, variables, self._access_token(refused=token))
        errors.check(answer, "shopify")
        body = answer.json()
        for error in body.get("errors", []):
            code = error.get("extensions", {}).get("code")
            if code == "THROTTLED":
                raise errors.Retry("rate_limited", "Shopify is throttling", wait=_restore_time(body))
            raise errors.from_code(code, error.get("message", ""))
        clock = parsedate_to_datetime(answer.headers["Date"])
        return body["data"], int(clock.timestamp()) * 1_000_000

    def _post(self, name: str, variables: dict, token: str) -> httpx.Response:
        return errors.call(self.http, "shopify", "POST", self.settings.shopify_url + GRAPHQL_PATH, timeout=TIMEOUT,
                           headers={"X-Shopify-Access-Token": token},
                           json={"query": DOCUMENTS[name], "variables": variables})

    def _access_token(self, refused: str | None = None) -> str:
        """The cached token. A new one if it ends within five minutes or Shopify has just refused it."""
        with self._token_lock:
            if self._token is None or self._token == refused or time.monotonic() >= self._renew_at:
                answer = errors.call(
                    self.http, "shopify", "POST", self.settings.shopify_url + "/admin/oauth/access_token",
                    timeout=TIMEOUT, data={"grant_type": "client_credentials",
                                           "client_id": self.settings.shopify_client_id,
                                           "client_secret": self.settings.shopify_client_secret})
                if answer.status_code in (400, 404):
                    raise errors.Park("auth", "Shopify refused the client ID or secret")
                errors.check(answer, "shopify")
                self._token = answer.json()["access_token"]
                self._renew_at = time.monotonic() + answer.json()["expires_in"] - 300
            return self._token


def _available(item: dict) -> int | None:
    level = item["inventoryLevel"]
    return level and next(q["quantity"] for q in level["quantities"] if q["name"] == "available")


def _restore_time(body: dict) -> float:
    """Seconds until Shopify has restored enough points for the same query."""
    cost = body["extensions"]["cost"]
    throttle = cost["throttleStatus"]
    return max((cost["requestedQueryCost"] - throttle["currentlyAvailable"]) / throttle["restoreRate"], 1)


@dataclass(frozen=True)
class StockNotice:
    delivery_id: str
    sku: str
    available: int
    seq: int


class Erp:
    """The ERP behind mock-erp. A client's ERP gets its own class with the same five methods."""

    def __init__(self, settings, http: httpx.Client):
        self.settings = settings
        self.http = http

    def ping(self) -> None:
        self._call("GET", "/healthz")

    def put_order(self, external_id: str, order: dict, key: str) -> tuple[str, dict[str, dict]]:
        """Create or replace an order. Return its ERP number and the stock it left: {sku: {available, seq}}."""
        answer = self._call("PUT", f"/orders/{external_id}", json=order, headers={"Idempotency-Key": key}).json()
        return answer["erp_id"], answer["stock"]

    def orders(self, created_from: str):
        """Yield every order created since then: external ID, order."""
        after = {}
        while True:
            page = self._call("GET", "/orders", params={"created_from": created_from, **after}).json()
            for row in page["orders"]:
                yield row["external_id"], row["order"]
            if page["next"] is None:
                return
            after = {"after": page["next"]}

    def stock(self) -> dict[str, tuple[int, int]]:
        """{sku: (available, seq)}"""
        return {row["sku"]: (row["available"], row["seq"]) for row in self._call("GET", "/stock").json()["stock"]}

    def read_webhook(self, headers, body: bytes) -> StockNotice | None:
        """What a webhook says, or None if its signature is wrong."""
        digest = hmac.new(self.settings.erp_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(headers.get("X-ERP-Signature", "").encode(), f"sha256={digest}".encode()):
            return None
        content = json.loads(body)
        return StockNotice(headers["X-ERP-Delivery-Id"], content["sku"], content["available"], content["seq"])

    def _call(self, method: str, path: str, headers: dict | None = None, **request) -> httpx.Response:
        answer = errors.call(self.http, "erp", method, self.settings.erp_base_url + path, timeout=TIMEOUT,
                             headers={"Authorization": f"Bearer {self.settings.erp_token}", **(headers or {})},
                             **request)
        errors.check(answer, "erp")
        return answer
