"""The web server: webhooks in, and the calls of n8n, scripts and the page."""

import base64
import hmac
import logging
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Self

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field, StringConstraints, model_validator

from hub import connect, drift, errors, intake, load, queue, status

log = logging.getLogger("hub.api")

WEB = Path(__file__).parent / "web"

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Approval(BaseModel):
    approved_by: Name
    alert_id: int | None = None


class Replay(Approval):
    reasons: list[str] | None = None


class Alert(BaseModel):
    kind: Literal["dead_letters", "drift"]
    text: str
    approval_url: str = Field(pattern=r"^https?://")


class Close(BaseModel):
    closed_by: Name


class Backfill(BaseModel):
    first: date = Field(alias="from")
    last: date = Field(alias="to")
    dry_run: bool
    approved_by: Name

    @model_validator(mode="after")
    def in_order(self) -> Self:
        if self.last < self.first:
            raise ValueError("'to' is before 'from'")
        return self


async def raw_body(request: Request) -> bytes:
    return await request.body()


Body = Annotated[bytes, Depends(raw_body)]


def create_app(settings, http: httpx.Client | None = None) -> FastAPI:
    http = http or httpx.Client()
    shopify, erp = connect.clients(settings, http)
    # Shopify waits five seconds. Without a database it has to hear so in time, and sends the webhook again.
    pool = ConnectionPool(settings.database_url, min_size=1, max_size=10, open=False, timeout=4,
                          kwargs={"autocommit": True})

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with pool:
            yield

    app = FastAPI(title="order-sync-hub", lifespan=lifespan, openapi_url=None)

    def connection():
        with pool.connection() as conn:
            yield conn

    Conn = Annotated[object, Depends(connection)]

    # Access

    token = f"Bearer {settings.hub_token}"
    password = "Basic " + base64.b64encode(f"ops:{settings.dashboard_password}".encode()).decode()

    def same(given: str, wanted: str) -> bool:
        return hmac.compare_digest(given.encode(), wanted.encode())

    def need_token(authorization: Annotated[str, Header()] = "") -> None:
        if not same(authorization, token):
            raise HTTPException(401, "This call needs the hub's token")

    def need_viewer(authorization: Annotated[str, Header()] = "") -> None:
        # Settings refuse an empty password in live mode.
        if settings.dashboard_password and not (same(authorization, password) or same(authorization, token)):
            raise HTTPException(401, "Sign in as ops", {"WWW-Authenticate": 'Basic realm="order-sync-hub"'})

    with_token, for_viewers = [Depends(need_token)], [Depends(need_viewer)]

    @app.exception_handler(errors.Retry)
    @app.exception_handler(errors.Park)
    def other_side_failed(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 502)

    # Webhooks

    @app.post("/webhooks/shopify")
    def shopify_webhook(request: Request, body: Body, conn: Conn) -> Response:
        return Response(status_code=intake.shopify(conn, settings, request.headers, body))

    @app.post("/webhooks/erp")
    def erp_webhook(request: Request, body: Body, conn: Conn) -> Response:
        return Response(status_code=intake.erp(conn, erp, request.headers, body))

    @app.get("/healthz")
    def healthz(conn: Conn) -> dict:
        conn.execute("select 1")
        return {"ok": True}

    # The page

    def send_file(name: str) -> FileResponse:
        return FileResponse(WEB / name, headers={
            "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                                       "img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                                       "frame-ancestors 'none'"})

    @app.get("/", dependencies=for_viewers)
    def page() -> FileResponse:
        return send_file("index.html")

    @app.get("/{name}", dependencies=for_viewers)
    def page_file(name: Literal["app.css", "app.js"]) -> FileResponse:
        return send_file(name)

    @app.get("/api/status", dependencies=for_viewers)
    def read_status(conn: Conn) -> dict:
        return status.read(conn, settings)

    @app.post("/api/dead-letters/ask", dependencies=for_viewers)
    def ask_again(conn: Conn) -> dict:
        """Forget that n8n was told. The next round of housekeeping tells it again."""
        return {"events": conn.execute("update events set notified_at = null where status = 'dead'").rowcount}

    # n8n and scripts

    @app.get("/api/dead-letters/summary", dependencies=with_token)
    def dead_letter_summary(conn: Conn) -> dict:
        return status.summary(conn)

    @app.post("/api/dead-letters/replay", dependencies=with_token)
    def replay(wanted: Replay, conn: Conn) -> dict:
        return {"events": queue.replay(conn, wanted.approved_by, wanted.reasons, wanted.alert_id)}

    @app.post("/api/alerts", dependencies=with_token)
    def raise_alert(alert: Alert, conn: Conn) -> dict:
        """Replace the open alert of this kind. The page shows the newest one.

        Slack hears of parked events once, until somebody answers. The form in that message releases
        everything that is parked by then, so it stays good when more orders join.
        """
        with conn.transaction():
            replaced = conn.execute("""update alerts set status = 'closed', closed_at = now(), closed_by = 'a newer alert'
                                        where kind = %s and status = 'open' returning in_slack""", (alert.kind,)).fetchall()
            told = alert.kind == "dead_letters" and any(in_slack for [in_slack] in replaced)
            [number] = conn.execute(
                "insert into alerts (kind, text, approval_url, in_slack) values (%s, %s, %s, %s) returning id",
                (alert.kind, alert.text, alert.approval_url, told)).fetchone()
        if settings.slack_webhook_url and not told:
            text = f"{alert.text} {alert.approval_url}"
            if alert.kind == "dead_letters":
                text += "\nThis is the only message until somebody answers, even if more orders are parked."
            try:
                http.post(settings.slack_webhook_url, json={"text": text}, timeout=5).raise_for_status()
                conn.execute("update alerts set in_slack = true where id = %s", (number,))
            except httpx.HTTPError as error:
                log.warning("Slack did not take alert %s: %s", number, type(error).__name__)
        return {"id": number}

    @app.post("/api/alerts/{number}/close", dependencies=with_token)
    def close_alert(number: int, wanted: Close, conn: Conn) -> dict:
        if not conn.execute("select 1 from alerts where id = %s", (number,)).fetchone():
            raise HTTPException(404, "There is no such alert")
        conn.execute("""update alerts set status = 'closed', closed_at = now(), closed_by = %s
                         where id = %s and status = 'open'""", (wanted.closed_by, number))
        return {"id": number}

    @app.post("/api/drift/run", dependencies=with_token)
    def run_drift(conn: Conn) -> dict:
        return drift.run(conn, shopify, erp, settings)

    @app.post("/api/drift/{run_id}/repair", dependencies=with_token)
    def repair(run_id: int, wanted: Approval, conn: Conn) -> dict:
        return {"records": drift.repair(conn, run_id, wanted.approved_by, wanted.alert_id)}

    @app.post("/api/backfill", dependencies=with_token)
    def backfill(wanted: Backfill, conn: Conn) -> dict:
        return load.backfill(conn, shopify, settings, wanted.first, wanted.last,
                             apply=not wanted.dry_run, by=wanted.approved_by)

    return app
