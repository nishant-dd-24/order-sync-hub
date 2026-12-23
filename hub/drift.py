"""The nightly check: compare both systems, report, and repair only what a person approved."""

import json
import time

from psycopg.types.json import Jsonb

from hub import load, queue

FIELDS = ("total", "currency", "email", "cancelled", "lines")


def run(conn, shopify, erp, settings) -> dict:
    """Compare every order and stock figure. Only what still differs on a second look is a difference."""
    run_id = conn.execute("insert into drift_runs default values returning id").fetchone()[0]
    counts, items = _compare(conn, shopify, erp, settings)
    if items:
        time.sleep(settings.drift_recheck_seconds)
        first = items
        counts, items = _compare(conn, shopify, erp, settings)
        items = {key: item for key, item in items.items() if key in first}
    counts["differences"] = len({entity for entity, _, _ in items})
    with conn.transaction():
        for (entity, kind, field), (shopify_value, erp_value, payload) in items.items():
            conn.execute(
                """insert into drift_items (run_id, entity, kind, field, shopify_value, erp_value, payload)
                   values (%s, %s, %s, %s, %s, %s, %s)""",
                (run_id, entity, kind, field, _text(shopify_value), _text(erp_value), payload and Jsonb(payload)))
        conn.execute(
            """update drift_runs set finished_at = now(), orders_shopify = %(orders_shopify)s,
                      orders_erp = %(orders_erp)s, orders_waiting = %(orders_waiting)s, skus = %(skus)s,
                      differences = %(differences)s
                where id = %(id)s""", {**counts, "id": run_id})
    return {"run_id": run_id, **counts, "items": [
        {"entity": entity, "kind": kind, "field": field, "shopify_value": _text(shopify_value),
         "erp_value": _text(erp_value)}
        for (entity, kind, field), (shopify_value, erp_value, _) in items.items()]}


def _compare(conn, shopify, erp, settings) -> tuple[dict, dict]:
    """Counts, and the differences: {(entity, kind, field): (Shopify's value, the ERP's value, Shopify's order)}."""
    since = settings.orders_since
    in_shopify = {order["id"]: order for order, _ in shopify.orders(load.created_between(since))}
    # Orders typed into the ERP by hand have no external ID of ours. They are not the hub's business.
    in_erp = {int(external_id.removeprefix("shopify:")): order for external_id, order in erp.orders(f"{since}T00:00:00Z")
              if external_id.startswith("shopify:")}
    waiting = {number for (number,) in conn.execute("select order_id from waiting_orders")}

    items = {}
    for number in sorted((in_shopify.keys() | in_erp.keys()) - waiting):
        entity, ours, theirs = f"order:{number}", in_shopify.get(number), in_erp.get(number)
        if theirs is None:
            items[entity, "missing_in_erp", None] = (None, None, ours)
        elif ours is None:
            items[entity, "extra_in_erp", None] = (None, None, None)
        else:
            for field in FIELDS:
                if ours[field] != theirs[field]:
                    items[entity, "field_mismatch", field] = (ours[field], theirs[field], ours)

    stock = load.read_stock(shopify, erp)
    load.save_pairs(conn, stock)
    _store_erp_figures(conn, stock)
    figures = conn.execute("select sku, expected from stock_view order by sku").fetchall()
    for sku, expected in figures:
        shown = stock.shopify[sku][1]
        if shown != expected:
            items[f"stock:{sku}", "field_mismatch", "available"] = (shown, expected, None)

    return {"orders_shopify": len(in_shopify), "orders_erp": len(in_erp), "orders_waiting": len(waiting),
            "skus": len(figures)}, items


def _store_erp_figures(conn, stock: load.Stock) -> None:
    """The ERP's webhook may have been lost. One row at a time, so that no order can deadlock with this."""
    for sku, seq in conn.execute("select sku, erp_seq from stock_state").fetchall():
        available, new_seq = stock.erp[sku]
        if new_seq > seq:
            conn.execute(
                """update stock_state set erp_available = %s, erp_seq = %s, updated_at = now()
                    where sku = %s and erp_seq < %s""", (available, new_seq, sku, new_seq))


def _text(value) -> str | None:
    return value if value is None or isinstance(value, str) else json.dumps(value)


def repair(conn, run_id: int, by: str, alert_id: int | None = None) -> int:
    """Queue one repair for every record that differs. Return how many.

    Orders that only the ERP has are left alone. A second approval finds nothing left to queue.
    """
    with conn.transaction():
        records = dict(conn.execute(
            """update drift_items set repair_queued_at = now()
                where run_id = %s and repair_queued_at is null and kind <> 'extra_in_erp'
            returning entity, payload""", (run_id,)).fetchall())
        for entity, order in sorted(records.items()):
            version = 0
            if order:  # Newer than what the ERP holds, so that its units count as waiting.
                version = conn.execute("select coalesce(max(version), -1) + 1 from order_state where order_id = %s",
                                       (order["id"],)).fetchone()[0]
            queue.enqueue(conn, source="repair", topic="repair", entity=entity, version=version,
                          payload=order or {}, delivery_id=f"repair:{run_id}:{entity}")
        conn.execute("insert into audit_log (actor, action, detail) values (%s, 'repair', %s)",
                     (by, Jsonb({"run_id": run_id, "records": len(records)})))
        conn.execute("""update alerts set status = 'closed', closed_at = now(), closed_by = %s
                         where id = %s and status = 'open'""", (by, alert_id))
    return len(records)
