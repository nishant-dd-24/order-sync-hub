"""One shape for an order, whether it comes from a webhook or from GraphQL.

The database never holds anything else about a customer.
"""

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from hub.errors import Park

UNREADABLE = (KeyError, TypeError, ValueError, AttributeError, InvalidOperation)


def from_webhook(body: dict) -> dict:
    try:
        return _order(
            number=body["id"], name=body["name"], created_at=body["created_at"], cancelled_at=body["cancelled_at"],
            email=body.get("email"), currency=body["currency"], total=body["current_total_price"],
            # Plain "quantity" still counts units that were refunded or removed.
            lines=[(line.get("sku"), line["current_quantity"], line["price"]) for line in body["line_items"]])
    except UNREADABLE as error:
        raise Park("validation", f"The order cannot be read: {type(error).__name__} {error}") from error


def from_graphql(node: dict, lines: list[dict]) -> dict:
    """lines are all of the order's lines, not only those on the node's first page."""
    try:
        return _order(
            number=int(node["legacyResourceId"]), name=node["name"], created_at=node["createdAt"],
            cancelled_at=node["cancelledAt"], email=node["email"], currency=node["currencyCode"],
            total=node["currentTotalPriceSet"]["shopMoney"]["amount"],
            lines=[(line["sku"], line["currentQuantity"], line["originalUnitPriceSet"]["shopMoney"]["amount"])
                   for line in lines])
    except UNREADABLE as error:
        raise Park("validation", f"The order cannot be read: {type(error).__name__} {error}") from error


def _order(number, name, created_at, cancelled_at, email, currency, total, lines) -> dict:
    if type(number) is not int:
        raise TypeError("the ID is not a number")
    if not all(type(quantity) is int for _, quantity, _ in lines):
        raise TypeError("a quantity is not a number")
    return {
        "id": number,
        "name": str(name),
        "created_at": _utc(created_at),
        "cancelled": cancelled_at is not None,
        "email": email or None,
        "currency": str(currency),
        "total": money(total),
        "lines": sorted(({"sku": sku or None, "quantity": quantity, "price": money(price)}
                         for sku, quantity, price in lines if quantity),
                        key=line_order),
    }


def line_order(line: dict) -> tuple:
    return line["sku"] or "", line["price"], line["quantity"]


def _utc(text: str) -> str:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError("a time has no offset")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def money(text: str) -> str:
    """Without trailing zeros: a webhook says 149.00 where GraphQL says 149.0."""
    amount = Decimal(text)
    if not amount.is_finite():
        raise ValueError("an amount is not a number")
    return f"{amount.normalize():f}"


def content_hash(order: dict) -> str:
    return hashlib.sha256(json.dumps(order, sort_keys=True).encode()).hexdigest()


def units(order: dict) -> Counter:
    """Units per SKU that the order takes out of stock."""
    taken = Counter()
    if not order["cancelled"]:
        for line in order["lines"]:
            taken[line["sku"]] += line["quantity"]
    return taken
