"""What happens to an event: orders go to the ERP, stock goes to Shopify.

Calls to the two systems happen outside a transaction. What a handler writes and the end of
its claim commit together.
"""

from uuid import NAMESPACE_URL, uuid5

from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

from hub import orders, queue
from hub.errors import Park, Settle


def handle(conn, event, shopify, erp, settings) -> str:
    """Handle a claimed event. Return its outcome for the log."""
    if event.entity.startswith("stock:"):
        return _stock(conn, event, shopify)
    return _order(conn, event, shopify, erp, settings)


def _finish(conn, event, status: str, reason: str | None = None) -> str:
    queue.finish(conn, event, status, reason)
    return f"{status}/{reason}" if reason else status


def _row(conn, statement: str, *values):
    with conn.cursor(row_factory=namedtuple_row) as cur:
        return cur.execute(statement, values).fetchone()


# Orders


def _order(conn, event, shopify, erp, settings) -> str:
    if event.order_id is None:
        raise Park("validation", "The order has no usable ID")
    repair, version = event.source == "repair", event.version
    if repair:  # The check that asked for it may be hours old.
        order, version = shopify.order(event.order_id)
        if order is None:
            return _finish(conn, event, "skipped", "gone_in_shopify")
    elif "lines" in event.payload:
        order = event.payload
    else:
        order = orders.from_webhook(event.payload)  # It could not be read when it arrived.

    if order["created_at"] < f"{settings.orders_since}T00:00:00Z":
        return _finish(conn, event, "skipped", "before_start")
    known = _row(conn, "select * from order_state where order_id = %s", event.order_id)
    content = orders.content_hash(order)
    if known and not repair:
        if version <= known.version:
            return _finish(conn, event, "skipped", "stale")
        if content == known.content_hash:
            with conn.transaction():
                # An older version that arrives after this one must still count as stale.
                conn.execute("update order_state set version = %s where order_id = %s", (version, event.order_id))
                return _finish(conn, event, "skipped", "in_sync")
    if any(line["sku"] is None for line in order["lines"]):
        raise Park("missing_sku", "A line has no SKU")

    erp_id, stock = erp.put_order(f"shopify:{event.order_id}", order, key=f"{event.delivery_id}:{content[:16]}")

    old, new = known.units if known else {}, orders.units(order)
    skus = sorted(old.keys() | new.keys())  # Sorted, so that two orders sharing SKUs cannot deadlock.
    with conn.transaction():
        conn.execute(
            """insert into order_state (order_id, version, content_hash, erp_id, units)
               values (%s, %s, %s, %s, %s)
               on conflict (order_id) do update
                  set version = greatest(order_state.version, excluded.version), content_hash = excluded.content_hash,
                      erp_id = excluded.erp_id, units = excluded.units, synced_at = now()""",
            (event.order_id, version, content, erp_id, Jsonb(new)))
        for sku in skus:
            # The answer leaves out a SKU that only the hub still had on this order, after a change in the ERP.
            figure = stock.get(sku, {"available": 0, "seq": -1})
            conn.execute(
                """update stock_state
                      set sold = sold + %(units)s, updated_at = now(),
                          erp_available = case when erp_seq < %(seq)s then %(available)s else erp_available end,
                          erp_seq = greatest(erp_seq, %(seq)s)
                    where sku = %(sku)s""",
                {"sku": sku, "units": new.get(sku, 0) - old.get(sku, 0), **figure})
        outcome = _finish(conn, event, "applied")
        for (sku,) in conn.execute(
                """select sku from stock_view
                    where sku = any(%s) and (shopify_available <> expected or explained <> expected) order by sku""",
                (skus,)):
            queue.enqueue(conn, source="repair", topic="stock.check", entity=f"stock:{sku}", version=0, payload={},
                          delivery_id=f"check:{event.id}:{event.claim_no}:{sku}")
    return outcome


# Stock


def _stock(conn, event, shopify) -> str:
    """Two figures of stock_view tell a sale, a change in the ERP and the hub's own write apart.

    expected:  what Shopify should show.
    explained: what it does show if only known orders have changed it since the hub last looked.

    The two differ after a sale below zero, and again when its units come back.
    """
    sku = event.entity.removeprefix("stock:")
    stock = _view(conn, sku)
    if stock is None:
        return _finish(conn, event, "skipped", "unmapped")
    if event.source == "erp":
        return _stock_from_erp(conn, event, shopify, sku)
    if event.source == "shopify":
        return _stock_from_shopify(conn, event, shopify, sku, stock)
    return _push(conn, event, shopify, sku)


def _view(conn, sku: str):
    """Both figures in one statement. Two could straddle another worker's commit and count an order twice."""
    return _row(conn, "select * from stock_view where sku = %s", sku)


def _stock_from_erp(conn, event, shopify, sku: str) -> str:
    # Stored at once, because the push below needs it. Harmless without the push: only newer figures are kept.
    stored = conn.execute(
        """update stock_state set erp_available = %s, erp_seq = %s, updated_at = now()
            where sku = %s and erp_seq <= %s""",
        (event.payload["available"], event.version, sku, event.version)).rowcount
    if not stored:
        return _finish(conn, event, "skipped", "stale")
    stock = _view(conn, sku)
    if stock.explained == stock.expected:
        return _finish(conn, event, "skipped", "echo")  # An order this hub wrote caused the change.
    return _push(conn, event, shopify, sku)


def _stock_from_shopify(conn, event, shopify, sku: str, stock) -> str:
    available = event.payload["available"]
    if event.version <= stock.shopify_version:
        return _finish(conn, event, "skipped", "stale")
    if available == stock.explained == stock.expected:
        with conn.transaction():
            _record(conn, sku, available, stock.known_sold, event.version)
            return _finish(conn, event, "skipped", "echo" if available == stock.shopify_available else "in_sync")
    if available != stock.explained and not event.settled:
        raise Settle("The order that explains this figure may still be on its way")
    return _push(conn, event, shopify, sku)


def _push(conn, event, shopify, sku: str) -> str:
    """Make Shopify show the expected figure."""
    item = _row(conn, "select inventory_item_id from sku_map where sku = %s", sku).inventory_item_id
    available, version = shopify.available(item)
    stock = _view(conn, sku)  # After the read, so that it knows at least the orders the figure contains.
    if available == stock.expected:
        with conn.transaction():
            _record(conn, sku, available, stock.known_sold, version)
            return _finish(conn, event, "skipped", "in_sync")
    explained = available == stock.explained
    if not explained and not event.settled:
        raise Settle("Shopify's figure has moved and the hub does not know why")

    key = uuid5(NAMESPACE_URL, f"{event.id}:{event.claim_no}:{available}:{stock.expected}")
    version = shopify.set_available(item, stock.expected, change_from=available, key=str(key))
    with conn.transaction():
        _record(conn, sku, stock.expected, stock.known_sold, version)
        if explained or event.source != "shopify":
            return _finish(conn, event, "applied")
        # Somebody edited stock in the wrong system.
        conn.execute(
            """insert into conflicts (event_id, entity, field, owner, owner_value, other_value)
               values (%s, %s, 'available', 'erp', %s, %s)""",
            (event.id, event.entity, stock.expected, available))
        return _finish(conn, event, "applied", "conflict")


def _record(conn, sku: str, available: int, known_sold: int, version: int) -> None:
    """Remember what Shopify shows, and how many units were known to be sold when it did."""
    conn.execute(
        """update stock_state set shopify_available = %s, shopify_sold = %s, updated_at = now(),
                                  shopify_version = greatest(shopify_version, %s)
            where sku = %s""",
        (available, known_sold, version, sku))
