"""An ERP that keeps orders by external ID, reserves stock for them, and counts every stock change."""

import hashlib
import hmac
import json
import os
from collections import Counter
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import httpx
from fastapi import FastAPI

from mocks.common import SHOWN, SKUS, UNITS, Mock, serve

PAGE = 100


def units_of(order: dict) -> Counter:
    units = Counter()
    if not order["cancelled"]:
        for line in order["lines"]:
            units[line["sku"]] += line["quantity"]
    return units


def seconds(moment: str) -> int:
    return int(datetime.fromisoformat(moment).timestamp())


class Erp(Mock):
    webhook_path = "/webhooks/erp"
    facts = {"seq": 0, "writes": 0}
    tables = [
        """create table orders (number integer primary key, external_id text not null unique,
                                created_at integer not null, body text not null)""",
        "create table stock (sku text primary key, available integer not null, seq integer not null)",
        """create table idempotency_keys (key text primary key, body text not null,
                                          status integer not null, answer text not null)""",
    ]

    def __init__(self, state: str, hub_url: str, token: str, webhook_secret: str):
        self.token = token
        self.webhook_secret = webhook_secret
        super().__init__(state, hub_url)

    def fill(self) -> None:
        self.db.executemany("insert into stock values (?, ?, 0)", [(sku, UNITS) for sku in SKUS])

    def state(self) -> dict:
        with self.change() as db:
            return {
                "orders": db.execute("select count(*) from orders").fetchone()[0],
                "writes": self.fact("writes"),
                "stock": {row["sku"]: row["available"] for row in db.execute("select * from stock order by sku")},
                "outbox": db.execute("select count(*) from outbox").fetchone()[0],
            }

    def newest_orders(self) -> dict:
        with self.change() as db:
            rows = []
            for row in db.execute("select * from orders order by number desc limit ?", (SHOWN,)).fetchall():
                order = json.loads(row["body"])
                rows.append([f"SO{row['number']}", order["name"],
                             "Cancelled" if order["cancelled"] else units_of(order).total(),
                             f"{order['currency']} {Decimal(order['total']):,.2f}"])
            return {"title": "ERP", "count": self.state()["orders"],
                    "columns": ["Number", "Shopify order", "Units", "Total"], "rows": rows}

    def set_stock(self, sku: str, available: int) -> None:
        """Goods received, or a stock count."""
        with self.change() as db:
            seq = self.fact("seq") + 1
            self.remember("seq", seq)
            db.execute("update stock set available = ?, seq = ? where sku = ?", (available, seq, sku))
            body = json.dumps({"sku": sku, "available": available, "seq": seq}).encode()
            signature = hmac.new(self.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
            self.announce({"X-ERP-Delivery-Id": str(uuid4()), "X-ERP-Signature": f"sha256={signature}"}, body)

    def answer(self, method: str, path: str, request: httpx.Request) -> httpx.Response:
        section, _, external_id = path.strip("/").removeprefix("_mock/").partition("/")
        if path.startswith("/_mock/"):
            return self._control(method, section, external_id, request)
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"code": "unauthorized"})
        match method, section:
            case "PUT", "orders" if external_id:
                return self._put_order(external_id, json.loads(request.content), request.headers.get("Idempotency-Key"))
            case "GET", "orders":
                return self._orders(request.url.params)
            case "GET", "stock":
                rows = self.db.execute("select * from stock order by sku")
                return httpx.Response(200, json={"stock": [dict(row) for row in rows]})
        return httpx.Response(404, json={"code": "not_found"})

    def _put_order(self, external_id: str, order: dict, key: str | None) -> httpx.Response:
        if not key:
            return httpx.Response(422, json={"code": "idempotency_key_missing"})
        body = json.dumps(order, sort_keys=True)
        if known := self.db.execute("select * from idempotency_keys where key = ?", (key,)).fetchone():
            if known["body"] != body:
                return httpx.Response(422, json={"code": "idempotency_key_reused"})
            return httpx.Response(known["status"], json=json.loads(known["answer"]))

        new = units_of(order)
        for sku in new:
            if self._stock(sku) is None:
                return httpx.Response(422, json={"code": "unknown_sku", "sku": sku})

        row = self.db.execute("select * from orders where external_id = ?", (external_id,)).fetchone()
        old = units_of(json.loads(row["body"])) if row else Counter()
        for sku in sorted(old | new):
            if old[sku] != new[sku]:
                self.set_stock(sku, self._stock(sku)["available"] + old[sku] - new[sku])
        number = self.db.execute(
            """insert into orders (number, external_id, created_at, body)
               values ((select coalesce(max(number), 10000) + 1 from orders), ?, ?, ?)
               on conflict (external_id) do update set body = excluded.body returning number""",
            (external_id, seconds(order["created_at"]), body)).fetchone()[0]
        self.remember("writes", self.fact("writes") + 1)

        status = 200 if row else 201
        answer = {"erp_id": f"SO{number}", "created": row is None, "stock": {
            sku: {"available": stock["available"], "seq": stock["seq"]}
            for sku in sorted(old | new) for stock in [self._stock(sku)]}}
        self.db.execute("insert into idempotency_keys values (?, ?, ?, ?)", (key, body, status, json.dumps(answer)))
        return httpx.Response(status, json=answer)

    def _stock(self, sku: str):
        return self.db.execute("select * from stock where sku = ?", (sku,)).fetchone()

    def _orders(self, query: httpx.QueryParams) -> httpx.Response:
        rows = self.db.execute(
            "select * from orders where created_at >= ? and number > ? order by number limit ?",
            (seconds(query["created_from"]), int(query.get("after") or 0), PAGE + 1)).fetchall()
        return httpx.Response(200, json={
            "orders": [{"external_id": row["external_id"], "order": json.loads(row["body"])} for row in rows[:PAGE]],
            "next": str(rows[PAGE - 1]["number"]) if len(rows) > PAGE else None})

    def _control(self, method: str, section: str, external_id: str, request: httpx.Request) -> httpx.Response:
        """Goods received, and changes behind the hub's back. The latter leave stock and webhooks alone."""
        match method, section:
            case "POST", "stock":
                self.set_stock(**json.loads(request.content))
                return httpx.Response(200, json={})
            case "DELETE", "orders":
                changed = self.db.execute("delete from orders where external_id = ?", (external_id,)).rowcount
                return httpx.Response(200 if changed else 404, json={})
            case "PATCH", "orders":
                changed = self.db.execute("update orders set body = json_patch(body, ?) where external_id = ?",
                                          (request.content.decode(), external_id)).rowcount
                return httpx.Response(200 if changed else 404, json={})
        return httpx.Response(404, json={"code": "not_found"})


def create_app() -> FastAPI:
    return serve(Erp(os.environ["STATE_FILE"], os.environ["HUB_URL"], token=os.environ["ERP_TOKEN"],
                     webhook_secret=os.environ["ERP_WEBHOOK_SECRET"]))
