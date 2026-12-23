"""First load and backfill: read orders from Shopify and queue what the ERP does not have yet."""

from dataclasses import dataclass
from datetime import date, timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from hub import orders, queue


@dataclass
class Stock:
    """One reading of the stock on both sides."""

    shopify: dict[str, tuple[int, int, int]]  # sku: item ID, available, version
    erp: dict[str, tuple[int, int]]  # sku: available, seq

    @property
    def paired(self) -> list[str]:
        return sorted(self.shopify.keys() & self.erp.keys())

    def report(self) -> dict:
        return {"paired": len(self.paired), "only_in_shopify": sorted(self.shopify.keys() - self.erp.keys()),
                "only_in_erp": sorted(self.erp.keys() - self.shopify.keys())}


def read_stock(shopify, erp) -> Stock:
    in_shopify, seen, repeated = {}, set(), set()
    for sku, item, available, version in shopify.inventory():
        if sku in seen:
            repeated.add(sku)
        seen.add(sku)
        if available is not None:
            in_shopify[sku] = (item, available, version)
    if repeated:
        raise ValueError(f"These SKUs belong to more than one Shopify variant: {', '.join(sorted(repeated))}")
    return Stock(in_shopify, erp.stock())


def save_pairs(conn, stock: Stock) -> None:
    """Bring sku_map up to date and keep a first reading of every new pair. Known pairs keep their figures."""
    skus = stock.paired
    with conn.transaction():
        conn.execute(
            """delete from sku_map m where not exists (
                 select 1 from unnest(%s::text[], %s::bigint[]) p(sku, item)
                  where p.sku = m.sku and p.item = m.inventory_item_id)""",
            (skus, [stock.shopify[sku][0] for sku in skus]))
        for sku in skus:
            item, available, version = stock.shopify[sku]
            new = conn.execute("insert into sku_map values (%s, %s) on conflict do nothing", (sku, item)).rowcount
            if new:
                # Shopify's figure already leaves out the units on orders the hub knows.
                conn.execute(
                    """insert into stock_state (sku, erp_available, erp_seq, shopify_available, shopify_version,
                                                shopify_sold)
                       values (%s, %s, %s, %s, %s,
                               coalesce((select units from waiting_units where sku = %s), 0))""",
                    (sku, *stock.erp[sku], available, version, sku))


def pair_skus(conn, shopify, erp) -> dict:
    stock = read_stock(shopify, erp)
    save_pairs(conn, stock)
    return stock.report()


def created_between(first: date, last: date | None = None) -> str:
    """A search for Shopify orders created on these days. The last day counts."""
    search = f"created_at:>='{first}T00:00:00Z'"
    return search if last is None else f"{search} created_at:<'{last + timedelta(days=1)}T00:00:00Z'"


def bootstrap(conn, shopify, erp, settings, *, apply: bool) -> dict:
    """Pair the SKUs and queue every order since ORDERS_SINCE. Without apply, only say what would happen."""
    stock = read_stock(shopify, erp)
    if apply:
        save_pairs(conn, stock)
    found, counts = _compare(conn, shopify, created_between(settings.orders_since))
    if apply:
        run = uuid4()
        with conn.transaction():  # In pieces, this deadlocks with running workers.
            _queue(conn, found)
            conn.execute("select 1 from stock_state order by sku for update")
            # Shopify's figures already include these orders.
            conn.execute(
                """update stock_state s set shopify_sold = v.known_sold from stock_view v
                    where v.sku = s.sku and not exists (
                          select 1 from events e where e.entity = 'stock:' || s.sku and e.source = 'shopify')""")
            for (sku,) in conn.execute("select sku from stock_view where explained <> expected order by sku"):
                queue.enqueue(conn, source="repair", topic="stock.check", entity=f"stock:{sku}", version=0,
                              payload={}, delivery_id=f"bootstrap:{run}:{sku}")
            conn.execute("insert into audit_log (actor, action, detail) values ('command line', 'bootstrap', %s)",
                         (Jsonb(counts),))
    return {**stock.report(), **counts, "applied": apply}


def backfill(conn, shopify, settings, first: date, last: date, *, apply: bool, by: str) -> dict:
    """Queue the orders of these days that the ERP does not have in their current form."""
    found, counts = _compare(conn, shopify, created_between(max(first, settings.orders_since), last))
    result = {**counts, "dry_run": not apply}
    with conn.transaction():
        if apply:
            _queue(conn, found)
        conn.execute("insert into audit_log (actor, action, detail) values (%s, 'backfill', %s)",
                     (by, Jsonb({"from": str(first), "to": str(last), **result})))
    return result


def _compare(conn, shopify, search: str) -> tuple[list[tuple[dict, int]], dict]:
    """The orders to queue, and how many there are to create, to update and unchanged."""
    known = dict(conn.execute("select order_id, content_hash from order_state").fetchall())
    found, counts = [], {"create": 0, "update": 0, "unchanged": 0}
    for order, version in shopify.orders(search):
        if order["id"] not in known:
            counts["create"] += 1
        elif known[order["id"]] != orders.content_hash(order):
            counts["update"] += 1
        else:
            counts["unchanged"] += 1
            continue
        found.append((order, version))
    return found, counts


def _queue(conn, found: list[tuple[dict, int]]) -> None:
    for order, version in found:
        queue.enqueue(conn, source="backfill", topic="orders/backfill", entity=f"order:{order['id']}",
                      version=version, payload=order, delivery_id=f"backfill:{order['id']}:{version}")
