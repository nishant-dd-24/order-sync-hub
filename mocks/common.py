"""What both mocks share: state in SQLite behind one lock, an outbox of webhooks, a web server.

Mock.handle takes and returns httpx objects. The web server and the tests call the same method.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import Event, RLock, Thread

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool

SKUS = [f"SKU-{number:03d}" for number in range(1, 81)]
UNITS = 500
SHOWN = 50  # orders on the mock's page

WEB = Path(__file__).parent / "web"
PAGE = {
    "/": (WEB / "page.html", "text/html; charset=utf-8"),
    "/page.js": (WEB / "page.js", "text/javascript; charset=utf-8"),
    "/app.css": (WEB.parent.parent / "hub" / "web" / "app.css", "text/css; charset=utf-8"),
}


class Mock:
    webhook_path: str
    tables: list[str]
    facts: dict[str, int]  # numbers to remember, with their first values

    def __init__(self, state: str, hub_url: str):
        self.hub_url = hub_url
        self.lock = RLock()
        self.db = sqlite3.connect(state, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        with self.change() as db:
            if db.execute("select 1 from sqlite_master where name = 'facts'").fetchone():
                return
            db.execute("create table facts (name text primary key, value integer not null)")
            db.executemany("insert into facts values (?, ?)", self.facts.items())
            db.execute("""create table outbox (id integer primary key autoincrement,
                                               headers text not null, body blob not null, times integer not null)""")
            for table in self.tables:
                db.execute(table)
            self.fill()

    def fill(self) -> None:
        """Put the first stock in place."""
        raise NotImplementedError

    def answer(self, method: str, path: str, request: httpx.Request) -> httpx.Response:
        raise NotImplementedError

    def state(self) -> dict:
        raise NotImplementedError

    def newest_orders(self) -> dict:
        """What the mock's page shows: title, count, columns, rows."""
        raise NotImplementedError

    @contextmanager
    def change(self) -> Iterator[sqlite3.Connection]:
        """One transaction, one thread at a time. Inside another one it joins that one."""
        with self.lock:
            if self.db.in_transaction:
                yield self.db
                return
            self.db.execute("begin immediate")
            try:
                yield self.db
            except BaseException:
                self.db.execute("rollback")
                raise
            self.db.execute("commit")

    def fact(self, name: str) -> int:
        return self.db.execute("select value from facts where name = ?", (name,)).fetchone()[0]

    def remember(self, name: str, value: int) -> None:
        self.db.execute("update facts set value = ? where name = ?", (value, name))

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.change():
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET" and request.url.path == "/_mock/state":
                return httpx.Response(200, json=self.state())
            if request.method == "GET" and request.url.path == "/_mock/orders":
                return httpx.Response(200, json=self.newest_orders())
            if request.method == "GET" and request.url.path in PAGE:
                file, kind = PAGE[request.url.path]
                return httpx.Response(200, content=file.read_bytes(), headers={"Content-Type": kind})
            return self.answer(request.method, request.url.path, request)

    # Webhooks

    def announce(self, headers: dict[str, str], body: bytes, times: int = 1) -> None:
        self.db.execute("insert into outbox (headers, body, times) values (?, ?, ?)",
                        (json.dumps({"Content-Type": "application/json", **headers}), body, times))

    def waiting(self) -> list[sqlite3.Row]:
        """The webhooks the hub has not accepted yet, oldest first."""
        with self.lock:
            return self.db.execute("select * from outbox order by id").fetchall()

    def send(self, client: httpx.Client, webhook: sqlite3.Row) -> bool:
        """Send one webhook. It leaves the outbox when the hub answers 2xx. The lock is not held meanwhile."""
        for _ in range(webhook["times"]):
            try:
                answer = client.post(self.hub_url + self.webhook_path,
                                     content=webhook["body"], headers=json.loads(webhook["headers"]))
            except httpx.TransportError:
                return False
            if not answer.is_success:
                return False
        with self.change() as db:
            db.execute("delete from outbox where id = ?", (webhook["id"],))
        return True

    def deliver(self, client: httpx.Client) -> bool:
        """Try every waiting webhook once. Return whether the hub accepted them all."""
        return all([self.send(client, webhook) for webhook in self.waiting()])


def serve(mock: Mock) -> FastAPI:
    stop = Event()

    def keep_delivering() -> None:
        with httpx.Client(timeout=5) as client:  # Shopify waits five seconds as well
            while not stop.wait(0.1 if mock.deliver(client) else 1):
                pass

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        Thread(target=keep_delivering, daemon=True).start()
        yield
        stop.set()

    app = FastAPI(lifespan=lifespan, openapi_url=None)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def everything(request: Request) -> Response:
        answer = await run_in_threadpool(mock.handle, httpx.Request(
            request.method, str(request.url), headers=request.headers.raw, content=await request.body()))
        return Response(answer.content, answer.status_code, headers=dict(answer.headers))

    return app
