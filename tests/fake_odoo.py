"""An Odoo 20 in memory, as far as the hub uses it. Its rules follow Odoo's source, branch 20.0.

Every call is one transaction. A confirmed order keeps its lines. Confirming sets the order date to now, and
the deadline of its delivery follows from that date. Fewer units on a line only make the delivery smaller while
both deadlines are the same. Otherwise Odoo plans a return, and the units stay claimed. (Seen in Odoo 20.0.)
Webhooks carry no signature and are sent once, after the change is stored.
"""

import base64
import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from mocks.common import SKUS, UNITS, Mock

TAX = Decimal("0.15")  # what Odoo adds to a line if nobody says otherwise


class OdooError(Exception):
    def __init__(self, status: int, name: str, message: str):
        super().__init__(message)
        self.status, self.name = status, name


def user_error(message: str) -> OdooError:
    return OdooError(422, "odoo.exceptions.UserError", message)


class FakeOdoo(Mock):
    webhook_path = "/webhooks/erp"
    facts = {"writes": 0}
    tables = [
        """create table products (id integer primary key, default_code text, name text not null,
                                  is_storable integer not null default 1, on_hand real not null default 0)""",
        "create table partners (id integer primary key, name text not null, email text)",
        """create table orders (id integer primary key, client_order_ref text, origin text, state text not null,
                                locked integer not null default 0, date_order text not null, deadline text,
                                partner_id integer not null, currency text not null)""",
        """create table lines (id integer primary key, order_id integer not null, product_id integer,
                               product_uom_qty real not null, price_unit real not null, tax real not null,
                               discount real not null, claimed real not null default 0,
                               delivered real not null default 0)""",
    ]

    def __init__(self, key: str = "erp-token", webhook_secret: str = "erp-secret"):
        self.key = key
        self.webhook_secret = webhook_secret
        self.currency = "USD"
        self.pricelist_discount = 0
        self.auto_lock = False
        self.reachable = lambda: True
        self.calls: list[str] = []
        super().__init__(":memory:", "http://hub")

    def fill(self) -> None:
        self.db.executemany("insert into products (default_code, name, on_hand) values (?, ?, ?)",
                            [(sku, f"Product {sku}", UNITS) for sku in SKUS])
        self.add_product("SHOPIFY-EXTRAS", storable=False)

    # What people do in Odoo

    def add_product(self, sku: str | None, on_hand: float = 0, storable: bool = True) -> int:
        return self.db.execute("insert into products (default_code, name, is_storable, on_hand) values (?, ?, ?, ?)",
                               (sku, f"Product {sku}", storable, on_hand)).lastrowid

    def set_stock(self, sku: str, available: float) -> None:
        """A stock count: as many units on the shelf as it takes to have this many left to sell."""
        with self.change() as db:
            product = self._product(sku)
            db.execute("update products set on_hand = ? where id = ?",
                       (available + self._outgoing(product["id"]), product["id"]))
            self._announce_stock(product["id"])

    def deliver_order(self, reference: str) -> None:
        """The goods of an order leave the warehouse."""
        with self.change() as db:
            for line in self._lines(self._order(reference)["id"]):
                db.execute("update products set on_hand = on_hand - ? where id = ? and is_storable",
                           (line["product_uom_qty"] - line["delivered"], line["product_id"]))
                db.execute("update lines set delivered = product_uom_qty where id = ?", (line["id"],))

    def change_order(self, reference: str, **values) -> None:
        with self.change() as db:
            for name, value in values.items():
                db.execute(f"update orders set {name} = ? where client_order_ref = ?", (value, reference))

    def add_line(self, reference: str, sku: str | None, quantity: float, price: float = 0) -> None:
        """Without a SKU it is a note."""
        with self.change() as db:
            db.execute("""insert into lines (order_id, product_id, product_uom_qty, price_unit, claimed, tax, discount)
                          values (?, ?, ?, ?, ?, 0, 0)""",
                       (self._order(reference)["id"], sku and self._product(sku)["id"], quantity, price, quantity))

    def copy_order(self, reference: str) -> int:
        """What must never happen by itself: a second order with the same reference."""
        with self.change() as db:
            order = self._order(reference)
            new = db.execute(
                """insert into orders (client_order_ref, origin, state, date_order, deadline, partner_id, currency)
                   select client_order_ref, origin, state, date_order, deadline, partner_id, currency from orders where id = ?""",
                (order["id"],)).lastrowid
            db.execute("""insert into lines (order_id, product_id, product_uom_qty, price_unit, claimed, tax, discount)
                          select ?, product_id, product_uom_qty, price_unit, claimed, tax, discount from lines where order_id = ?""",
                       (new, order["id"]))
            return new

    # Looking at it

    def state(self) -> dict:
        with self.change() as db:
            return {"orders": db.execute("select count(*) from orders").fetchone()[0], "writes": self.fact("writes"),
                    "stock": {row["default_code"]: int(row["on_hand"] - self._outgoing(row["id"])) for row in
                              db.execute("select * from products where is_storable and default_code is not null").fetchall()},
                    "outbox": db.execute("select count(*) from outbox").fetchone()[0]}

    def newest_orders(self) -> dict:
        raise NotImplementedError

    def found(self, reference: str | None = None) -> list[dict]:
        """Every order, or those with this reference, with its lines, the empty ones included."""
        with self.change() as db:
            rows = db.execute("select o.*, p.email, p.name as customer from orders o join partners p on p.id = o.partner_id order by o.id")
            return [{**dict(row), "total": float(self._total(row["id"])), "lines": [
                        (line["default_code"], line["product_uom_qty"], line["price_unit"]) for line in self._lines(row["id"])]}
                    for row in rows.fetchall() if reference in (None, row["client_order_ref"])]

    def partners(self) -> list[tuple[str, str | None]]:
        return [tuple(row) for row in self.db.execute("select name, email from partners order by id")]

    def _product(self, sku: str):
        return self.db.execute("select * from products where default_code = ?", (sku,)).fetchone()

    def _order(self, reference: str):
        return self.db.execute("select * from orders where client_order_ref = ?", (reference,)).fetchone()

    def _lines(self, order: int) -> list:
        return self.db.execute("""select l.*, p.default_code, p.is_storable from lines l left join products p on p.id = l.product_id
                                   where order_id = ? order by l.id""", (order,)).fetchall()

    def _outgoing(self, product: int) -> float:
        return self.db.execute(
            """select coalesce(sum(claimed - delivered), 0) from lines l join orders o on o.id = l.order_id
                where l.product_id = ? and o.state = 'sale'""", (product,)).fetchone()[0]

    def _total(self, order: int) -> Decimal:
        return sum((round(Decimal(str(line["product_uom_qty"])) * Decimal(str(line["price_unit"]))
                          * (1 + Decimal(str(line["tax"]))) * (1 - Decimal(str(line["discount"])) / 100), 2)
                    for line in self._lines(order)), Decimal(0))

    # Webhooks

    def _announce_stock(self, product: int) -> None:
        """The automation rule on stock.quant with the field Product. requests turns user:password in a URL into this header."""
        password = base64.b64encode(f"hub:{self.webhook_secret}".encode()).decode()
        self.announce({"Authorization": f"Basic {password}"}, json.dumps(
            {"_action": "Tell the hub(#7)", "_id": 9000 + product, "_model": "stock.quant", "product_id": product}).encode())

    def send(self, client: httpx.Client, webhook) -> bool:
        """Once, whatever the answer is."""
        super().send(client, webhook)
        with self.change() as db:
            db.execute("delete from outbox where id = ?", (webhook["id"],))
        return True

    def deliver(self, client: httpx.Client) -> bool:
        return not self.reachable() or super().deliver(client)

    # JSON-2

    def handle(self, request: httpx.Request) -> httpx.Response:
        try:
            with self.change():  # An error takes back everything the call has done.
                return httpx.Response(200, json=self._call(request))
        except OdooError as error:
            return httpx.Response(error.status, json={
                "name": error.name, "message": str(error), "arguments": [str(error)], "context": {}, "debug": "Traceback"})

    def _call(self, request: httpx.Request):
        if request.headers.get("Authorization", "").lower() != f"bearer {self.key}":
            raise OdooError(401, "werkzeug.exceptions.Unauthorized", "Invalid apikey")
        start, _, path = request.url.path.partition("/json/2/")
        model, _, method = path.partition("/")
        action = getattr(self, f"_{model.replace('.', '_')}__{method}", None)
        if request.method != "POST" or start or action is None:
            raise OdooError(404, "werkzeug.exceptions.NotFound", "Did you mean POST /json/2/<model>/<method>?")
        self.calls.append(f"{model}/{method}")
        arguments = json.loads(request.content)
        arguments.pop("context", None)
        try:
            return action(**arguments)
        except TypeError as error:
            raise OdooError(422, "werkzeug.exceptions.UnprocessableEntity", str(error)) from error

    def _res_users__context_get(self):
        return {"lang": "en_US", "tz": "UTC", "uid": 7}

    def _product_product__search_read(self, domain, fields, limit=None, order=None):
        rows = [{**dict(row), "is_storable": bool(row["is_storable"]), "qty_available": row["on_hand"],
                 "outgoing_qty": self._outgoing(row["id"])}
                for row in self.db.execute("select * from products order by id").fetchall()]
        return search(rows, domain, fields, limit, order)

    def _res_partner__search_read(self, domain, fields, limit=None, order=None):
        return search([dict(row) for row in self.db.execute("select * from partners")], domain, fields, limit, order)

    def _res_partner__create(self, vals_list):
        return [self.db.execute("insert into partners (name, email) values (?, ?)",
                                (values["name"], values.get("email") or None)).lastrowid for values in vals_list]

    def _sale_order__web_search_read(self, domain, specification, limit=None, order=None):
        rows = search([dict(row) for row in self.db.execute("select * from orders")], domain, None, limit, order)
        return {"length": len(rows), "records": self._sale_order__web_read([row["id"] for row in rows], specification)}

    def _sale_order__web_read(self, ids, specification):
        return [{"id": number, **self._shown(number, specification)} for number in ids]

    def _shown(self, number: int, wanted: dict) -> dict:
        order = dict(self.db.execute("select * from orders where id = ?", (number,)).fetchone())
        partner = self.db.execute("select * from partners where id = ?", (order["partner_id"],)).fetchone()
        full = {
            "name": f"S{number:05}", "origin": order["origin"] or False, "client_order_ref": order["client_order_ref"] or False, "state": order["state"],
            "date_order": order["date_order"], "amount_total": float(self._total(number)), "locked": bool(order["locked"]),
            "currency_id": {"id": 1, "name": order["currency"]},
            "partner_id": {"id": partner["id"], "email": partner["email"] or False},
            "order_line": [{
                "id": line["id"], "product_uom_qty": line["product_uom_qty"], "price_unit": line["price_unit"],
                "product_id": line["product_id"] and {"id": line["product_id"], "default_code": line["default_code"] or False} or False}
                for line in self._lines(number)]}
        return {name: full[known(name, full)] for name in wanted}

    def _sale_order__create(self, vals_list):
        numbers = []
        for values in vals_list:
            values = {"date_order": now(), "origin": None, "client_order_ref": None, **values}
            numbers.append(self.db.execute(
                "insert into orders (client_order_ref, origin, state, date_order, partner_id, currency) values (?, ?, 'draft', ?, ?, ?)",
                (values["client_order_ref"], values["origin"], values["date_order"], values["partner_id"], self.currency)).lastrowid)
            self._write_lines(numbers[-1], values.get("order_line", []))
        self.remember("writes", self.fact("writes") + 1)
        return numbers

    def _sale_order__write(self, ids, vals):
        for number in ids:
            for name in vals.keys() - {"order_line"}:
                known(name, {"client_order_ref", "origin", "date_order", "partner_id"})
                self.db.execute(f"update orders set {name} = ? where id = ?", (vals[name], number))
            self._write_lines(number, vals.get("order_line", []))
        self.remember("writes", self.fact("writes") + 1)
        return True

    def _write_lines(self, number: int, commands: list) -> None:
        order = self.db.execute("select * from orders where id = ?", (number,)).fetchone()
        for command, line_id, values in commands:
            if command == 2 and order["state"] == "sale":
                raise user_error("Once a sales order is confirmed, you can't remove one of its lines")
            if order["locked"]:
                raise user_error("It is forbidden to modify the following fields in a locked order:\nQuantity")
            if command == 2:
                self.db.execute("delete from lines where id = ?", (line_id,))
                continue
            tax = TAX if "tax_ids" not in values else 0
            assert values.get("tax_ids", [[6, 0, []]]) == [[6, 0, []]]
            if command == 0:
                line_id = self.db.execute(
                    "insert into lines (order_id, product_id, product_uom_qty, price_unit, tax, discount) values (?, ?, ?, ?, ?, ?)",
                    (number, values["product_id"], values["product_uom_qty"], values["price_unit"], float(tax),
                     values.get("discount", self.pricelist_discount))).lastrowid
            else:
                line = self.db.execute("select * from lines where id = ? and order_id = ?", (line_id, number)).fetchone()
                if line["product_id"] != values.get("product_id", line["product_id"]):
                    raise user_error("You cannot modify the product of this order line.")
                if values["product_uom_qty"] < line["delivered"]:
                    raise user_error("The ordered quantity of a sale order line cannot be decreased below the amount already "
                                     "delivered. Instead, create a return in your inventory.")
                self.db.execute("update lines set product_uom_qty = ?, price_unit = ? where id = ?",
                                (values["product_uom_qty"], values["price_unit"], line_id))
            if order["state"] == "sale":
                self._claim(line_id, same_deadline=order["date_order"] == order["deadline"])
                self._moved(line_id)

    def _claim(self, line: int, same_deadline: bool) -> None:
        self.db.execute("update lines set claimed = product_uom_qty where id = ? and (product_uom_qty > claimed or ?)",
                        (line, same_deadline))

    def _moved(self, line: int) -> None:
        product = self.db.execute("""select p.id from lines l join products p on p.id = l.product_id
                                      where l.id = ? and p.is_storable""", (line,)).fetchone()
        if product:
            self._announce_stock(product["id"])

    def _set_state(self, ids, state: str, **values) -> None:
        for number in ids:
            self.db.execute("update orders set state = ? where id = ?", (state, number))
            for name, value in values.items():
                self.db.execute(f"update orders set {name} = ? where id = ?", (value, number))
            for line in self._lines(number):
                self._moved(line["id"])

    def _states(self, ids) -> set[str]:
        return {self.db.execute("select state from orders where id = ?", (number,)).fetchone()[0] for number in ids}

    def _sale_order__action_confirm(self, ids):
        if self._states(ids) - {"draft", "sent"}:
            raise user_error("Some orders are not in a state requiring confirmation.")
        moment = now()
        for number in ids:
            self.db.execute("update lines set claimed = product_uom_qty where order_id = ?", (number,))
        self._set_state(ids, "sale", date_order=moment, deadline=moment, locked=self.auto_lock)
        return True

    def _sale_order__action_cancel(self, ids):
        if any(self.db.execute("select locked from orders where id = ?", (number,)).fetchone()[0] for number in ids):
            raise user_error("You cannot cancel a locked order. Please unlock it first.")
        self._set_state(ids, "cancel")
        return True

    def _sale_order__action_draft(self, ids):
        if self._states(ids) <= {"cancel", "sent"}:
            self._set_state(ids, "draft")
        return True


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def known(name: str, fields) -> str:
    if name not in fields:
        raise OdooError(500, "builtins.ValueError", f"Invalid field {name!r}")
    return name


COMPARE = {
    "=": lambda value, wanted: (value or False) == wanted, "!=": lambda value, wanted: (value or False) != wanted,
    ">": lambda value, wanted: value > wanted, ">=": lambda value, wanted: value >= wanted,
    "in": lambda value, wanted: value in wanted,
    "=like": lambda value, wanted: bool(value) and wanted.endswith("%") and value.startswith(wanted[:-1]),
}


def search(rows: list[dict], domain: list, fields: list[str] | None, limit: int | None, order: str | None) -> list[dict]:
    """Every condition has to hold. Sorted by ID, like most of Odoo."""
    assert order in (None, "id"), order
    for name, operator, wanted in domain:
        rows = [row for row in rows if COMPARE[operator](row[known(name, row)], wanted)]
    rows = sorted(rows, key=lambda row: row["id"])[:limit]
    if fields is None:
        return rows
    return [{"id": row["id"], **{name: False if row[known(name, row)] is None else row[name] for name in fields}} for row in rows]
