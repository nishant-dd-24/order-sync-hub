"""What people are told: the summary in an alert, and the data of the page."""

from psycopg.rows import dict_row

# Reasons that pass by themselves. A replay is enough once the other side answers again.
TRANSIENT = ["erp_unavailable", "shopify_unavailable", "rate_limited", "crashed", "internal_error"]

REASONS = {
    "erp_unavailable": "The ERP is not answering",
    "shopify_unavailable": "Shopify is not answering",
    "rate_limited": "The other side asked the hub to slow down",
    "crashed": "The worker stopped while handling it",
    "internal_error": "The hub failed while handling it",
    "auth": "The hub's sign-in was refused",
    "validation": "The data was refused or cannot be read",
    "unknown_sku": "The ERP does not know one of its SKUs",
    "missing_sku": "One of its lines has no SKU",
    "not_stocked": "The item is not stocked at this location",
}

WAITING = """
with waiting as (
  select order_id, coalesce(payload ->> 'name', '#' || order_id) as name, status, reason, attempts, received_at
    from waiting_orders
  union all
  select null, 'No number', status, reason, attempts, received_at
    from events where entity like 'unreadable:%%' and status in ('pending','in_progress','dead'))
"""


def explain(reason: str | None) -> str:
    if reason is None:
        return "Nothing, it is on its way"
    return REASONS.get(reason, f"The ERP refused it: {reason}")


def plural(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number:,} {noun}s"


def summary(conn) -> dict:
    """What is parked and why, with the text of the alert."""
    by_reason = dict(conn.execute(
        "select reason, count(*) from events where status = 'dead' group by reason order by count(*) desc, reason"
    ).fetchall())
    orders, stock = conn.execute(
        """select count(distinct entity) filter (where entity not like 'stock:%'),
                  count(*) filter (where entity like 'stock:%') from events where status = 'dead'""").fetchone()
    parts = [plural(number, noun) for number, noun in ((orders, "order"), (stock, "stock update")) if number]
    text = " ".join([f"{' and '.join(parts) or 'Nothing'} parked.", *(f"{explain(reason)}." for reason in by_reason)])
    return {"count": sum(by_reason.values()), "orders": orders, "by_reason": by_reason, "text": text}


def read(conn, settings) -> dict:
    """Everything the page shows. No customer data."""
    def rows(statement: str, *values) -> list[dict]:
        with conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(statement, values).fetchall()

    def row(statement: str, *values) -> dict | None:
        return next(iter(rows(statement, *values)), None)

    counts = row(WAITING + """
        select count(*) filter (where status <> 'dead') as moving,
               count(*) filter (where status = 'dead') as parked,
               count(*) filter (where status = 'dead' and reason <> all(%s)) as needs_fix from waiting""", TRANSIENT)
    waiting = rows(WAITING + """
        select name, received_at, attempts as tries, reason, status = 'dead' as parked
          from waiting order by received_at desc, order_id desc limit 50""")
    counted = row("select shopify, missing as lost, counted_at from order_count") or {
        "shopify": None, "lost": None, "counted_at": None}
    sides = {side["name"]: side for side in rows("select * from endpoints")}
    alerts = {alert["kind"]: alert for alert in rows(
        "select kind, text, approval_url, created_at from alerts where status = 'open' order by id")}
    parked_stock = rows("""select substr(entity, 7) as sku, reason from events
                            where status = 'dead' and entity like 'stock:%%' order by finished_at desc, id desc""")
    activity = row("select at, actor, action, detail from audit_log order by id desc limit 1")
    return {
        "now": row("select now()")["now"],
        "demo": settings.sync_mode == "mock",
        "orders": {"in_erp": row("select count(*) from order_state")["count"], **counts, **counted},
        "events": row("""select count(*) filter (where status in ('pending','in_progress')) as pending,
                                count(*) filter (where status = 'dead') as parked from events"""),
        "parked_stock": {"count": len(parked_stock), "newest": [
            {"sku": update["sku"], "text": explain(update["reason"])} for update in parked_stock[:3]]},
        "waiting": [{**order, "text": explain(order["reason"])} for order in waiting],
        **{name: sides.get(name) or {"name": name, "ok": True, "since": None, "last_error": None}
           for name in ("shopify", "erp")},
        "alert": alerts.get("dead_letters"),
        "left_parked": _left_parked(row),
        "check": row("""
            select r.finished_at, r.orders_shopify, r.orders_erp, r.orders_waiting, r.skus, r.differences,
                   count(distinct i.entity) filter (where i.entity like 'order:%%' and i.kind <> 'extra_in_erp')
                     as order_differences,
                   count(distinct i.entity) filter (where i.entity like 'stock:%%') as stock_differences,
                   coalesce(bool_or(i.repair_queued_at is not null), false) as repair_approved
              from drift_runs r left join drift_items i on i.run_id = r.id
             where r.finished_at is not null group by r.id order by r.id desc limit 1"""),
        "check_alert": alerts.get("drift"),
        "backfill_url": settings.n8n_webhook_url.rstrip("/") + "/form/backfill",
        "activity": activity and {"at": activity["at"], "text": _describe(**activity)},
    }


def _left_parked(row) -> dict | None:
    """Who decided to leave the parked events as they are. None if that question is still open."""
    return row("""
        select a.closed_by as by, a.closed_at as at from alerts a
         where a.kind = 'dead_letters' and a.id = (select max(id) from alerts where kind = 'dead_letters')
           and a.status = 'closed'
           and exists (select 1 from events where status = 'dead')
           and not exists (select 1 from events where status = 'dead'
                              and (notified_at is null or notified_at > a.closed_at))""")


def _describe(at, actor: str, action: str, detail: dict) -> str:
    match action:
        case "bootstrap":
            return f"First load queued {plural(detail['create'] + detail['update'], 'order')}"
        case "replay":
            return f"{actor} released {plural(detail['events'], 'parked event')}"
        case "repair":
            return f"{actor} approved the repair of {plural(detail['records'], 'record')}"
        case "backfill" if detail["dry_run"]:
            return f"{actor} previewed a backfill"
        case "backfill":
            return f"{actor} queued {plural(detail['create'] + detail['update'], 'order')} with a backfill"
    return f"{actor}: {action}"
