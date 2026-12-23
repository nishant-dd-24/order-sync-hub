"""What the tests share: a fresh schema, both mocks in memory, and no network. Postgres is always real."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from threading import Event, Thread
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import namedtuple_row

from hub import clients, drift, intake, load, worker
from hub.__main__ import migrate
from hub.config import Settings
from mocks.erp import Erp
from mocks.shopify import Shopify


@contextmanager
def fresh_schema() -> Iterator[str]:
    """An empty copy of the tables in the database hub_test. Yields its connection string."""
    server = make_conninfo(Settings().database_url, dbname="hub_test")
    name = f"test_{uuid4().hex}"
    url = make_conninfo(server, options=f"-c search_path={name}")
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(sql.SQL("create schema {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(url) as conn:
                migrate(conn)
            yield url
        finally:
            admin.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(name)))


class Killed(BaseException):
    """The worker process dies. Nothing in the hub may catch this."""


class World:
    """A shop, an ERP and the hub between them."""

    def __init__(self, url: str, **settings):
        self.url = url
        self.settings = Settings(**{
            "database_url": url, "sync_mode": "mock", "hub_token": "hub-token", "dashboard_password": "",
            "orders_since": "2026-11-01", "shopify_shop": "shop", "shopify_client_id": "app",
            "shopify_client_secret": "shop-secret", "shopify_location_id": 1, "erp_base_url": "http://erp",
            "erp_token": "erp-token", "erp_webhook_secret": "erp-secret",
            "drift_recheck_seconds": 0, "n8n_alert_url": "http://n8n:5678/webhook/dead-letters"} | settings, _env_file=None)
        self.shopify = Shopify(":memory:", "http://hub", client_id="app", client_secret="shop-secret")
        self.erp = Erp(":memory:", "http://hub", token="erp-token", webhook_secret="erp-secret")
        self.erp_down = False
        self.around_erp = None  # a test can wrap calls to the ERP: around_erp(request, call)
        self.http = httpx.Client(transport=httpx.MockTransport(self._route))
        self.shopify_client = clients.Shopify(self.settings, self.http)
        self.erp_client = clients.Erp(self.settings, self.http)
        self.conn = psycopg.connect(url, autocommit=True)
        self.intake_conn = psycopg.connect(url, autocommit=True)

    def close(self) -> None:
        self.conn.close()
        self.intake_conn.close()

    def _route(self, request: httpx.Request) -> httpx.Response:
        match request.url.host:
            case "shop":
                return self.shopify.handle(request)
            case "erp":
                if self.erp_down:
                    raise httpx.ConnectError("connection refused")
                return self.around_erp(request, self.erp.handle) if self.around_erp else self.erp.handle(request)
            case "hub":
                return httpx.Response(self.receive(request.url.path, request.headers, request.content))
        raise AssertionError(f"call outside the stack: {request.url}")

    def receive(self, path: str, headers, body: bytes) -> int:
        """What the web server does with a webhook. Returns the status."""
        if path == "/webhooks/shopify":
            return intake.shopify(self.intake_conn, self.settings, headers, body)
        return intake.erp(self.intake_conn, self.erp_client, headers, body)

    # Time

    def pair(self) -> dict:
        return load.pair_skus(self.conn, self.shopify_client, self.erp_client)

    def bootstrap(self, apply: bool = True) -> dict:
        return load.bootstrap(self.conn, self.shopify_client, self.erp_client, self.settings, apply=apply)

    def backfill(self, first: str, last: str, apply: bool = True) -> dict:
        return load.backfill(self.conn, self.shopify_client, self.settings, date.fromisoformat(first),
                             date.fromisoformat(last), apply=apply, by="Nishant")

    def drift(self) -> dict:
        return drift.run(self.conn, self.shopify_client, self.erp_client, self.settings)

    def step(self, conn=None) -> bool:
        return worker.step(conn or self.conn, self.shopify_client, self.erp_client, self.settings)

    def work(self) -> None:
        """Handle everything that is due now."""
        while self.step():
            pass

    def deliver(self) -> None:
        self.shopify.deliver(self.http)
        self.erp.deliver(self.http)

    def send(self, webhooks) -> None:
        """Deliver these of Shopify's webhooks, in this order."""
        for webhook in webhooks:
            assert self.shopify.send(self.http, webhook)

    def webhooks(self, topic: str) -> list:
        """Shopify's waiting webhooks whose topic starts like this."""
        return [w for w in self.shopify.waiting() if json.loads(w["headers"])["X-Shopify-Topic"].startswith(topic)]

    def skip_waits(self) -> int:
        return self.conn.execute(
            "update events set next_attempt_at = now() where status = 'pending' and next_attempt_at > now()").rowcount

    def settle(self) -> None:
        """Deliver, work and skip every wait until nothing is left to do."""
        while True:
            self.deliver()
            self.work()
            if not self.skip_waits() and not self.shopify.waiting() and not self.erp.waiting():
                return

    def run_workers(self, count: int, until) -> None:
        """Work with several threads until the condition holds. A thread that fails fails the test."""
        stop, failures = Event(), []

        def run():
            try:
                with psycopg.connect(self.url, autocommit=True) as conn:
                    while not stop.is_set():
                        if not self.step(conn):
                            stop.wait(0.002)
            except BaseException as error:
                failures.append(error)
                stop.set()

        threads = [Thread(target=run) for _ in range(count)]
        for thread in threads:
            thread.start()
        try:
            while not until() and not stop.wait(0.01):
                pass
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=30)
        if failures:
            raise failures[0]

    # Looking at the result

    def query(self, statement: str, *values) -> list:
        with self.conn.cursor(row_factory=namedtuple_row) as cur:
            return cur.execute(statement, values).fetchall()

    def value(self, statement: str, *values):
        return self.conn.execute(statement, values).fetchone()[0]

    def events(self, entity: str = "%") -> list:
        return self.query("select * from events where entity like %s order by id", entity)

    def outcomes(self, entity: str = "%") -> list[tuple[str, str | None]]:
        return [(event.status, event.reason) for event in self.events(entity)]

    def open_events(self) -> int:
        return self.value("select count(*) from events where status in ('pending','in_progress','dead')")

    def conflicts(self) -> list:
        return self.query("select * from conflicts order by id")

    def erp_orders(self) -> dict[int, dict]:
        rows = self.erp.db.execute("select body from orders order by number").fetchall()
        return {order["id"]: order for order in (json.loads(row["body"]) for row in rows)}

    def erp_units(self, number: int) -> dict[str, int]:
        return {line["sku"]: line["quantity"] for line in self.erp_orders()[number]["lines"]}

    def stock_writes(self) -> int:
        """How often the hub wrote stock to Shopify."""
        return self.shopify.db.execute("select count(*) from idempotency_keys").fetchone()[0]

    def shopify_shows(self, sku: str) -> int:
        return self.shopify.state()["stock"][sku]

    def assert_stock_is_equal(self) -> None:
        shop, erp = self.shopify.state()["stock"], self.erp.state()["stock"]
        assert {sku: units for sku, units in shop.items() if units != max(erp[sku], 0)} == {}
        assert self.query("select * from stock_view where greatest(explained, 0) <> expected") == []
