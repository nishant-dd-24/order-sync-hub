import argparse
import logging
import signal
import sys
from datetime import date
from pathlib import Path
from threading import Event

import httpx
import psycopg
import uvicorn

from hub import connect, drift, errors, load, queue, status, worker
from hub.api import create_app
from hub.config import Settings

SCHEMA = Path(__file__).parent.parent / "db" / "schema.sql"


def main(arguments: list[str] | None = None) -> None:
    options = parse(arguments)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    if options.command == "api":
        uvicorn.run(create_app(settings), host="0.0.0.0", port=8000, access_log=False)
    elif options.command == "worker":
        stop = Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: stop.set())
        worker.run(settings, stop)
    else:
        try:
            with psycopg.connect(settings.database_url, autocommit=True) as conn:
                print(COMMANDS[options.command](conn, settings, options))
        except (errors.Retry, errors.Park, ValueError) as error:
            sys.exit(f"Stopped: {error}")


def parse(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m hub")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create the tables")
    commands.add_parser("api", help="run the web server")
    commands.add_parser("worker", help="run the worker")
    command = commands.add_parser("bootstrap", help="first load: say what would happen, or do it")
    command.add_argument("--apply", action="store_true")
    command = commands.add_parser("backfill", help="queue the orders of some days that the ERP does not have")
    command.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    command.add_argument("--to", dest="last", type=date.fromisoformat, required=True)
    command.add_argument("--apply", action="store_true")
    command.add_argument("--by", required=True, help="your name, for the audit log")
    commands.add_parser("drift", help="compare both systems")
    command = commands.add_parser("replay", help="release parked events")
    command.add_argument("--by", required=True, help="your name, for the audit log")
    command.add_argument("--reason", action="append", help="only events parked for this reason; can be repeated")
    commands.add_parser("status", help="say whether anything is stuck or lost")
    command = commands.add_parser("subscribe", help="create missing webhook subscriptions in Shopify")
    command.add_argument("--url", required=True)
    return parser.parse_args(arguments)


def connect_clients(settings) -> tuple:
    return connect.clients(settings, httpx.Client())


def migrate(conn) -> bool:
    """Create the tables if they are not there yet. Return whether that was needed.

    Tables from before Slack was told only once per outage get the column for it.
    """
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('order-sync-hub migrate'))")
        if conn.execute("select to_regclass('events')").fetchone()[0]:
            conn.execute("alter table alerts add column if not exists in_slack boolean not null default false")
            return False
        conn.execute(SCHEMA.read_text())
        return True


def show_migrate(conn, settings, options) -> str:
    return "Created the tables." if migrate(conn) else "The tables are already there."


def show_bootstrap(conn, settings, options) -> str:
    result = load.bootstrap(conn, *connect_clients(settings), settings, apply=options.apply)
    lines = [f"{result['paired']} SKUs exist on both sides."]
    for side, name in (("only_in_shopify", "Shopify"), ("only_in_erp", "the ERP")):
        if result[side]:
            lines.append(f"Only in {name}, so not synced: {', '.join(result[side])}")
    lines.append(f"{status.plural(result['create'], 'order')} to create, {result['update']} to update, "
                 f"{result['unchanged']} unchanged.")
    lines.append(f"Queued {status.plural(result['create'] + result['update'], 'order')}." if options.apply
                 else "Nothing was written. Add --apply to carry this out.")
    return "\n".join(lines)


def show_backfill(conn, settings, options) -> str:
    if options.last < options.first:
        raise ValueError("--to is before --from")
    shopify, _ = connect_clients(settings)
    result = load.backfill(conn, shopify, settings, options.first, options.last, apply=options.apply, by=options.by)
    return (f"{result['create']} to create, {result['update']} to update, {result['unchanged']} unchanged. "
            + ("Queued." if options.apply else "Nothing was written. Add --apply to carry this out."))


def show_drift(conn, settings, options) -> str:
    result = drift.run(conn, *connect_clients(settings), settings)
    compared = f"{result['orders_shopify']} orders in Shopify, {result['orders_erp']} in the ERP, {result['skus']} SKUs."
    if not result["differences"]:
        return f"No differences. {compared}"
    verb = "differs" if result["differences"] == 1 else "differ"
    # Values are left out: one of them could be a customer's address.
    return "\n".join([f"{status.plural(result['differences'], 'record')} {verb}. {compared}",
                      *(f"  {item['entity']}  {item['kind']}  {item['field'] or ''}".rstrip()
                        for item in result["items"])])


def show_replay(conn, settings, options) -> str:
    return f"Released {status.plural(queue.replay(conn, options.by, options.reason), 'event')}."


def show_status(conn, settings, options) -> str:
    now = status.read(conn, settings)
    orders = now["orders"]
    counted = ("Shopify's orders are not counted yet" if orders["lost"] is None
               else f"{orders['shopify']} in Shopify, {orders['lost']} lost")
    lines = [f"Orders: {orders['parked']} parked, {orders['moving']} on their way, {orders['in_erp']} in the ERP, "
             f"{counted}."]
    if now["parked_stock"]["count"]:
        lines.append(f"{status.plural(now['parked_stock']['count'], 'stock update')} parked.")
    for side, name in (("erp", "The ERP"), ("shopify", "Shopify")):
        if not now[side]["ok"]:
            lines.append(f"{name} has not answered since {now[side]['since'].astimezone():%H:%M:%S %Z}.")
    return "\n".join(lines)


def show_subscribe(conn, settings, options) -> str:
    shopify, _ = connect_clients(settings)
    created = shopify.subscribe(options.url)
    return f"Created {status.plural(len(created), 'subscription')}{': ' + ', '.join(created) if created else ''}."


COMMANDS = {
    "migrate": show_migrate, "bootstrap": show_bootstrap, "backfill": show_backfill, "drift": show_drift,
    "replay": show_replay, "status": show_status, "subscribe": show_subscribe,
}

if __name__ == "__main__":
    main()
