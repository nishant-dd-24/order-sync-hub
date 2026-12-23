"""Work that no event asks for."""

from hub import load


def count_orders(conn, shopify, settings) -> None:
    """Compare Shopify's order count with the orders the hub knows. Call it every second.

    The comparison waits five seconds after the count, so that an order whose webhook is under way
    is not reported as lost.
    """
    reading = conn.execute(
        "select shopify, counted_at, counted_at <= now() - interval '5 seconds' from order_count_reading").fetchone()
    if reading is None:
        recent = conn.execute("select 1 from order_count where counted_at > now() - make_interval(secs => %s)",
                              (settings.count_interval_seconds,)).fetchone()
        if not recent:
            count = shopify.count_orders(load.created_between(settings.orders_since))
            conn.execute("insert into order_count_reading (shopify, counted_at) values (%s, now()) on conflict do nothing",
                         (count,))
        return
    count, counted_at, ripe = reading
    if ripe:
        with conn.transaction():
            conn.execute(
                """insert into order_count (shopify, counted_at, missing)
                   select %(count)s, %(at)s, greatest(%(count)s - count(*), 0) from (
                     select order_id::text from order_state
                      union
                     select coalesce(order_id::text, entity) from events
                      where (order_id is not null or entity like 'unreadable:%%')
                        and status in ('pending','in_progress','dead')) known
                   on conflict (only_row) do update
                      set shopify = excluded.shopify, counted_at = excluded.counted_at, missing = excluded.missing""",
                {"count": count, "at": counted_at})
            conn.execute("delete from order_count_reading")
