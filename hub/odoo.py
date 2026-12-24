"""Odoo 20 behind the same five methods as Erp, over its JSON-2 API.

Each call is a transaction of its own. An order is found by its customer reference, then created or changed,
then confirmed. Every step can be repeated, so an order that was interrupted is finished by the next try.
"""

import base64
import hmac
import json
import math
import re
import time
from decimal import Decimal
from threading import Lock
from uuid import uuid4

import httpx

from hub import errors, orders
from hub.clients import StockNotice

EXTRAS = "SHOPIFY-EXTRAS"  # the product on the line for shipping, discounts and tax
NO_EMAIL = "Shopify customer without email"
OUTLIVES = 120  # seconds that Odoo may go on with a request after the hub has given up: its limit_time_real
PAGE = 200
ORDER = {
    "name": {}, "client_order_ref": {}, "origin": {}, "state": {}, "amount_total": {},
    "currency_id": {"fields": {"name": {}}}, "partner_id": {"fields": {"email": {}}},
    "order_line": {"fields": {"product_id": {"fields": {"default_code": {}}}, "product_uom_qty": {}, "price_unit": {}}},
}


class Unanswered(errors.Retry):
    """The request was sent, but no answer came from Odoo itself."""


class Odoo:
    def __init__(self, settings, http: httpx.Client):
        self.settings = settings
        self.http = http
        self._new_customer = Lock()

    def ping(self) -> None:
        self._call("res.users", "context_get")

    # Orders

    def put_order(self, external_id: str, order: dict, key: str) -> tuple[str, dict[str, dict]]:
        """Create or replace an order. Return its number in Odoo and the stock it left: {sku: {available, seq}}.

        Odoo knows no idempotency keys. The reference takes their place, because only one worker has an order
        at a time. So this must end well before the lease does.
        """
        ends = time.monotonic() + self.settings.lease_seconds / 2
        found = self._find(external_id, ends)
        before = found["order_line"] if found else []
        # Odoo's order date stays the day of the confirmation. Deliveries hang on it: with another date, fewer
        # units on a line would become a return, and the units would stay claimed.
        values = {"client_order_ref": external_id, "origin": f"{order['name']} ({order['created_at'][:10]})",
                  "order_line": self._lines(order, before, ends)}
        if not found or _email(found) != order["email"]:
            values["partner_id"] = self._customer(order["email"], ends)

        if found:
            ids = [found["id"]]
            if found["state"] == "cancel" and not order["cancelled"]:
                self._change("sale.order", "action_draft", ends, ids=ids)
            self._change("sale.order", "write", ends, ids=ids, vals=values)
        else:
            ids = self._change("sale.order", "create", ends, vals_list=[values])
        [now] = self._call("sale.order", "web_read", ends, ids=ids,
                           specification={name: ORDER[name] for name in ("name", "state", "currency_id")})
        if now["currency_id"]["name"] != order["currency"]:
            raise errors.Park("validation", f"Odoo keeps this order in {now['currency_id']['name']}, "
                                            f"Shopify sold it in {order['currency']}")
        if order["cancelled"] and now["state"] != "cancel":
            self._change("sale.order", "action_cancel", ends, ids=ids)
        elif not order["cancelled"] and now["state"] != "sale":
            self._change("sale.order", "action_confirm", ends, ids=ids)

        skus = {line["sku"] for line in order["lines"]} | {_sku(line) for line in before}
        stock = self._stock([["default_code", "in", sorted(skus - {None})]], ends)
        return now["name"], {sku: {"available": available, "seq": seq} for sku, (available, seq) in stock.items()}

    def orders(self, created_from: str):
        """Yield every order created since then: external ID, and what the nightly check compares."""
        found, last = {}, 0
        while True:
            page = self._call("sale.order", "web_search_read", specification=ORDER, limit=PAGE, order="id", domain=[
                ["client_order_ref", "=like", "shopify:%"], ["id", ">", last]])["records"]
            for record in page:
                if _created(record) >= created_from[:10]:
                    found.setdefault(record["client_order_ref"], []).append(record)
            if len(page) < PAGE:
                break
            last = page[-1]["id"]
        for external_id, records in found.items():
            yield external_id, _order(_current(records))

    def _find(self, external_id: str, ends: float) -> dict | None:
        records = _current(self._call("sale.order", "web_search_read", ends, specification=ORDER, order="id",
                                      domain=[["client_order_ref", "=", external_id]])["records"])
        if len(records) > 1:
            raise errors.Park("validation", f"Odoo has {len(records)} orders with the reference {external_id}. "
                                            "Cancel all but one")
        return records[0] if records else None

    def _change(self, model: str, method: str, ends: float, **arguments):
        """A call that changes something. Without an answer, Odoo may still finish it.

        A new try that does not find the order yet would create it a second time, and a late change could undo
        a newer one. So the order is held until Odoo would have stopped the request.
        """
        try:
            return self._call(model, method, ends, **arguments)
        except Unanswered as error:
            raise errors.Retry(error.reason, str(error), hold=OUTLIVES) from error

    def _lines(self, order: dict, before: list[dict], ends: float) -> list[list]:
        """The commands that turn the lines in Odoo into those of the order.

        A confirmed order keeps its lines. The ones that are not needed any more get a quantity of 0.
        """
        wanted = [(line["sku"], line["quantity"], float(line["price"])) for line in order["lines"]]
        extras = float(Decimal(order["total"]) - sum(
            line["quantity"] * Decimal(line["price"]) for line in order["lines"]))
        if extras:
            wanted.append((EXTRAS, 1, extras))
        products = self._products({sku for sku, _, _ in wanted}, ends)

        there = {}
        for line in before:
            if line["product_id"]:
                there.setdefault(_sku(line), []).append(line)
        commands = []
        for sku, quantity, price in wanted:
            # Prices come from Shopify. Odoo must not add a tax or a discount of its own.
            values = {"product_uom_qty": quantity, "price_unit": price, "discount": 0, "tax_ids": [[6, 0, []]]}
            if there.get(sku):
                commands.append([1, there[sku].pop(0)["id"], values])
            else:
                commands.append([0, 0, {"product_id": products[sku], **values}])
        return commands + [[1, line["id"], {"product_uom_qty": 0, "price_unit": line["price_unit"]}]
                           for lines in there.values() for line in lines if line["product_uom_qty"]]

    def _products(self, skus: set[str], ends: float) -> dict[str, int]:
        products = {}
        for row in self._call("product.product", "search_read", ends, fields=["default_code"],
                              domain=[["default_code", "in", sorted(skus)]]):
            if row["default_code"] in products:
                raise _ambiguous(row["default_code"])
            products[row["default_code"]] = row["id"]
        for sku in sorted(skus - products.keys()):
            raise errors.Park("unknown_sku", f"Odoo has no product with the SKU {sku}")
        return products

    def _customer(self, email: str | None, ends: float) -> int:
        """The first customer with this email. All that the hub knows about a customer is the email."""
        name, address = (email, email) if email else (NO_EMAIL, False)
        domain = [["email", "=", address]] if email else [["name", "=", name], ["email", "=", False]]
        with self._new_customer:  # Two orders of the same new customer may arrive together.
            for row in self._call("res.partner", "search_read", ends, domain=domain, fields=["id"], limit=1, order="id"):
                return row["id"]
            return self._change("res.partner", "create", ends, vals_list=[{"name": name, "email": address}])[0]

    # Stock

    def stock(self) -> dict[str, tuple[int, int]]:
        """{sku: (available, seq)}"""
        return self._stock([["default_code", "!=", False]])

    def _stock(self, domain: list, ends: float | None = None) -> dict[str, tuple[int, int]]:
        """What is on hand and not claimed by any confirmed order, reserved or not.

        Odoo counts no changes. The hub's clock at the start of a read takes the place of that counter: after a
        change there is always a read that starts later, and it wins over all that started before the change.
        """
        figures, last = {}, 0
        while True:
            seq = time.time_ns() // 1000
            page = self._call("product.product", "search_read", ends, limit=PAGE, order="id",
                              fields=["default_code", "qty_available", "outgoing_qty"],
                              domain=[["is_storable", "=", True], ["id", ">", last], *domain])
            for row in page:
                if row["default_code"] in figures:
                    raise _ambiguous(row["default_code"])
                figures[row["default_code"]] = (math.floor(round(row["qty_available"] - row["outgoing_qty"], 6)), seq)
            if len(page) < PAGE:
                return figures
            last = page[-1]["id"]

    def read_webhook(self, headers, body: bytes) -> StockNotice | None:
        """What a webhook says, or None if its password is wrong.

        Odoo does not sign webhooks, but it sends the user and password of their URL. The body only says which
        product to look at. The figure is read from Odoo, which sends a webhook after it has stored the change.
        """
        password = base64.b64encode(f"hub:{self.settings.erp_webhook_secret}".encode()).decode()
        if not hmac.compare_digest(headers.get("Authorization", "").encode(), f"Basic {password}".encode()):
            return None
        product = json.loads(body).get("product_id")
        if not product:
            raise errors.Park("validation", "The webhook names no product. Add the field Product to it in Odoo")
        for sku, (available, seq) in self._stock([["id", "=", product]]).items():
            return StockNotice(f"odoo:{uuid4()}", sku or f"product {product}", available, seq)
        return StockNotice(f"odoo:{uuid4()}", f"product {product}", 0, 0)

    # The API

    def _call(self, model: str, method: str, ends: float | None = None, **arguments):
        """Call a method of a model. Give up at `ends`, a time of the monotonic clock."""
        left = 15 if ends is None else min(15, ends - time.monotonic())
        if left <= 0:
            raise errors.Retry("erp_unavailable", "Odoo took too long")
        headers = {"Authorization": f"bearer {self.settings.erp_token}"}
        if self.settings.erp_database:
            headers["X-Odoo-Database"] = self.settings.erp_database
        url = f"{self.settings.erp_base_url.rstrip('/')}/json/2/{model}/{method}"
        try:
            answer = errors.call(self.http, "erp", "POST", url, headers=headers, json=arguments,
                                 timeout=httpx.Timeout(left, connect=min(5, left)))
        except errors.Retry as error:
            if isinstance(error.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
                raise
            raise Unanswered(error.reason, str(error)) from error
        if not answer.is_success:
            _fail(answer)
        return answer.json()


def _fail(answer: httpx.Response) -> None:
    """Raise what an error means. Odoo names the exception. A page from a proxy in between has no name."""
    try:
        name, message = answer.json()["name"], str(answer.json()["message"])[:300]
    except (ValueError, KeyError, TypeError):
        name = message = ""
    if answer.status_code == 409 or name.startswith("psycopg2.") or name.endswith(".ConcurrencyError"):
        raise errors.Retry("rate_limited", f"Odoo was busy: {name}")  # It does answer, so it is not down.
    if answer.status_code == 422 or (answer.status_code == 500 and name):
        raise errors.Park("validation", f"Odoo: {message}")  # Asking again gives the same answer.
    if answer.status_code >= 500:
        raise Unanswered("erp_unavailable", f"erp answered {answer.status_code}")
    errors.check(answer, "erp")


def _ambiguous(sku: str) -> errors.Park:
    return errors.Park("validation", f"Two products in Odoo have the SKU {sku}")


def _current(records: list[dict]) -> list[dict]:
    """The records that count. If there is more than one order, a person may have cancelled the others."""
    return [record for record in records if record["state"] != "cancel"] or records[-1:]


def _order(records: list[dict]) -> dict:
    """What the nightly check compares. Two orders with one reference are added up, so that they differ."""
    lines = [{"sku": _sku(line), "quantity": _whole(line["product_uom_qty"]), "price": orders.money(str(line["price_unit"]))}
             for record in records for line in record["order_line"]
             if line["product_uom_qty"] and _sku(line) != EXTRAS]
    return {
        "cancelled": records[0]["state"] == "cancel",
        "email": _email(records[0]),
        "currency": records[0]["currency_id"]["name"],
        "total": orders.money(str(round(sum(record["amount_total"] for record in records), 2))),
        "lines": sorted(lines, key=orders.line_order),
    }


def _sku(line: dict) -> str | None:
    return (line["product_id"] and line["product_id"]["default_code"]) or None


def _email(record: dict) -> str | None:
    return record["partner_id"]["email"] or None


def _whole(quantity: float) -> int | float:
    return int(quantity) if quantity == int(quantity) else quantity


def _created(record: dict) -> str:
    """The day the order was placed in Shopify. An order counts if a person has changed that text."""
    day = re.search(r"\((\d{4}-\d\d-\d\d)\)$", record["origin"] or "")
    return day[1] if day else "9999"
