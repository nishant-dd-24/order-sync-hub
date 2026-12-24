"""Webhooks: verify, reduce, insert, answer. Nothing here calls Shopify.

Only Odoo is asked for something, because its webhooks do not hold the figure.

Both functions return the HTTP status. A repeated delivery gets a 200 and is not stored again.
"""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

from hub import orders, queue
from hub.errors import Park

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def shopify(conn, settings, headers, body: bytes) -> int:
    digest = hmac.new(settings.shopify_client_secret.encode(), body, hashlib.sha256).digest()
    if not hmac.compare_digest(headers.get("X-Shopify-Hmac-Sha256", "").encode(), base64.b64encode(digest)):
        return 401
    topic = headers["X-Shopify-Topic"]
    delivery = {
        "source": "shopify", "topic": topic, "delivery_id": headers["X-Shopify-Webhook-Id"],
        # Shopify sends nanoseconds. fromisoformat cuts them to microseconds.
        "version": (datetime.fromisoformat(headers["X-Shopify-Triggered-At"]) - EPOCH) // timedelta(microseconds=1),
    }
    if topic.startswith("orders/"):
        _order(conn, delivery, body)
    elif topic == "inventory_levels/update":
        _stock(conn, delivery, json.loads(body), settings.shopify_location_id)
    return 200


def _order(conn, delivery: dict, body: bytes) -> None:
    try:
        content = json.loads(body)
    except ValueError:
        content = {"not_json": body.decode(errors="replace")}
    try:
        order = orders.from_webhook(content)
    except Park as unreadable:
        # Sending it again would not help, and refusing it would lose it. So it is kept as it came.
        number = content.get("id") if isinstance(content, dict) else None
        entity = f"order:{number}" if type(number) is int else f"unreadable:{delivery['delivery_id']}"
        queue.enqueue(conn, **delivery, entity=entity, payload=content,
                      status="dead", reason=unreadable.reason, error=str(unreadable))
    else:
        queue.enqueue(conn, **delivery, entity=f"order:{order['id']}", payload=order)


def _stock(conn, delivery: dict, content: dict, location: int) -> None:
    item, available = content["inventory_item_id"], content["available"]
    sku = _one(conn, "select sku from sku_map where inventory_item_id = %s", item)
    if content["location_id"] != location:
        skip = "other_location"
    elif sku is None:
        skip = "unmapped"
    elif available is None:
        skip = "not_stocked"
    else:
        skip = None
    queue.enqueue(conn, **delivery, entity=f"stock:{sku or f'item {item}'}", payload={"available": available},
                  status="skipped" if skip else "pending", reason=skip)


def erp(conn, client, headers, body: bytes) -> int:
    notice = client.read_webhook(headers, body)
    if notice is None:
        return 401
    known = _one(conn, "select sku from sku_map where sku = %s", notice.sku)
    queue.enqueue(conn, source="erp", topic="stock", delivery_id=notice.delivery_id, version=notice.seq,
                  entity=f"stock:{notice.sku}", payload={"available": notice.available},
                  status="pending" if known else "skipped", reason=None if known else "unmapped")
    return 200


def _one(conn, statement: str, value):
    row = conn.execute(statement, (value,)).fetchone()
    return row and row[0]
