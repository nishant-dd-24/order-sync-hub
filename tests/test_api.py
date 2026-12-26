"""The web server, the command line and the housekeeping loop."""

import json
import re
import time
from threading import Event, Thread
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from hub import housekeeping, queue, worker
from hub.__main__ import main, migrate
from hub.api import create_app
from support import World, fresh_schema

TOKEN = {"Authorization": "Bearer hub-token"}
FORM = "http://localhost:5678/form-waiting/7?signature=abc"


@pytest.fixture
def new_world():
    worlds = []
    with fresh_schema() as url:
        def make(**settings):
            worlds.append(World(url, **settings))
            worlds[-1].pair()
            return worlds[-1]
        yield make
        for world in worlds:
            world.close()


@pytest.fixture
def world(new_world):
    return new_world()


@pytest.fixture
def api(world):
    with TestClient(create_app(world.settings, http=world.http)) as client:
        yield client


def park_orders(world, count=1):
    """Orders placed while the ERP is down. It is up again afterwards."""
    world.erp_down = True
    world.shopify.place_orders(count)
    world.settle()
    world.erp_down = False


# Without a database

def test_shopify_hears_in_time_that_a_webhook_was_not_stored(world):
    """It waits five seconds, and only an answer other than 2xx makes it send the webhook again."""
    settings = world.settings.model_copy(update={"database_url": "postgresql://hub:hub@127.0.0.1:1/hub"})
    with TestClient(create_app(settings, http=world.http), raise_server_exceptions=False) as api:
        started = time.monotonic()
        answer = api.post("/webhooks/shopify", content=b"{}")
        assert answer.status_code >= 500
        assert time.monotonic() - started < 4.8


# Who may do what

TOKEN_CALLS = [
    ("GET", "/api/dead-letters/summary"), ("POST", "/api/dead-letters/replay"), ("POST", "/api/alerts"),
    ("POST", "/api/alerts/1/close"), ("POST", "/api/drift/run"), ("POST", "/api/drift/1/repair"),
    ("POST", "/api/backfill"),
]


@pytest.mark.parametrize("method, path", TOKEN_CALLS)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer ü".encode()}],
                         ids=["no token", "wrong token", "not ascii"])
def test_token_calls_need_the_token(api, method, path, headers):
    assert api.request(method, path, headers=headers, json={}).status_code == 401


def test_the_password_does_not_open_token_calls(new_world):
    world = new_world(dashboard_password="secret")
    with TestClient(create_app(world.settings, http=world.http)) as api:
        for method, path in TOKEN_CALLS:
            assert api.request(method, path, auth=("ops", "secret"), json={}).status_code == 401


def test_viewer_calls_need_the_password_once_there_is_one(new_world):
    world = new_world(dashboard_password="secret")
    with TestClient(create_app(world.settings, http=world.http)) as api:
        for method, path in [("GET", "/api/status"), ("POST", "/api/dead-letters/ask")]:
            refused = api.request(method, path)
            assert refused.status_code == 401
            assert refused.headers["WWW-Authenticate"].startswith("Basic")
            assert api.request(method, path, auth=("ops", "wrong")).status_code == 401
            assert api.request(method, path, auth=("someone", "secret")).status_code == 401
            assert api.request(method, path, auth=("ops", "secret")).status_code == 200
            assert api.request(method, path, headers=TOKEN).status_code == 200


def test_viewer_calls_are_open_in_the_demo(api):
    assert api.get("/api/status").status_code == 200
    assert api.get("/healthz").json() == {"ok": True}


# The page


def test_page_and_its_files_need_the_password_too(new_world):
    world = new_world(dashboard_password="secret")
    with TestClient(create_app(world.settings, http=world.http)) as api:
        for path in ("/", "/app.css", "/app.js"):
            assert api.get(path).status_code == 401
            assert api.get(path, auth=("ops", "secret")).status_code == 200


def test_page_loads_nothing_from_elsewhere(api):
    page = api.get("/")

    assert page.headers["Content-Type"].startswith("text/html")
    assert "default-src 'none'" in page.headers["Content-Security-Policy"]
    assert "Reading the queue." in page.text, "not a word about figures before the first answer"
    for path in ("/", "/app.css", "/app.js"):
        assert not re.search(r"""["'(=]\s*(https?:)?//""", api.get(path).text)
    assert "innerHTML" not in api.get("/app.js").text


# Webhooks


def test_webhooks_arrive_through_the_web_server(world, api):
    world.shopify.place_order({"SKU-001": 1})
    webhook = world.webhooks("orders/")[0]
    headers = json.loads(webhook["headers"])

    assert api.post("/webhooks/shopify", content=webhook["body"], headers=headers).status_code == 200
    assert api.post("/webhooks/shopify", content=webhook["body"] + b" ", headers=headers).status_code == 401
    world.erp.set_stock("SKU-002", 9)
    [webhook] = world.erp.waiting()
    headers = json.loads(webhook["headers"])
    assert api.post("/webhooks/erp", content=webhook["body"], headers=headers).status_code == 200
    assert api.post("/webhooks/erp", content=b"{}", headers=headers).status_code == 401
    assert [event.entity for event in world.events()] == ["order:1001", "stock:SKU-002"]


# Dead letters and alerts


def test_summary_says_what_is_parked_and_why(world, api):
    empty = api.get("/api/dead-letters/summary", headers=TOKEN).json()
    assert (empty["count"], empty["orders"], empty["by_reason"]) == (0, 0, {})

    park_orders(world, 37)
    assert api.get("/api/dead-letters/summary", headers=TOKEN).json() == {
        "count": 37, "orders": 37, "by_reason": {"erp_unavailable": 37},
        "text": "37 orders parked. The ERP is not answering."}

    world.shopify.place_order({"NEW-1": 1})
    world.shopify.unstock("SKU-009")
    world.erp.set_stock("SKU-009", 1)
    world.settle()
    mixed = api.get("/api/dead-letters/summary", headers=TOKEN).json()
    assert (mixed["count"], mixed["orders"]) == (39, 38)
    assert mixed["text"].startswith("38 orders and 1 stock update parked. The ERP is not answering.")
    assert "SKU" in mixed["text"]


def test_replay_releases_and_closes_the_alert(world, api):
    park_orders(world, 2)
    alert = api.post("/api/alerts", headers=TOKEN, json={
        "kind": "dead_letters", "text": "2 orders parked.", "approval_url": FORM}).json()["id"]

    assert api.post("/api/dead-letters/replay", headers=TOKEN, json={"alert_id": alert}).status_code == 422
    assert api.post("/api/dead-letters/replay", headers=TOKEN,
                    json={"approved_by": "  ", "alert_id": alert}).status_code == 422
    assert world.value("select count(*) from events where status = 'dead'") == 2

    answer = api.post("/api/dead-letters/replay", headers=TOKEN, json={"approved_by": "Nishant", "alert_id": alert})
    assert answer.json() == {"events": 2}
    [row] = world.query("select status, closed_by from alerts")
    assert (row.status, row.closed_by) == ("closed", "Nishant")
    world.settle()
    assert len(world.erp_orders()) == 2


def test_replay_can_name_reasons(world, api):
    park_orders(world, 1)
    world.shopify.place_order({"NEW-1": 1})
    world.settle()

    answer = api.post("/api/dead-letters/replay", headers=TOKEN,
                      json={"approved_by": "Nishant", "alert_id": None, "reasons": ["erp_unavailable"]})

    assert answer.json() == {"events": 1}
    assert world.outcomes("order:1002") == [("dead", "unknown_sku")]


def test_new_alert_closes_older_ones_of_its_kind(world, api):
    def raise_alert(kind):
        return api.post("/api/alerts", headers=TOKEN, json={"kind": kind, "text": "t", "approval_url": FORM}).json()["id"]

    first, other, second = raise_alert("dead_letters"), raise_alert("drift"), raise_alert("dead_letters")

    assert dict(world.conn.execute("select id, status from alerts").fetchall()) == {
        first: "closed", other: "open", second: "open"}
    assert api.post("/api/alerts", headers=TOKEN, json={"kind": "x", "text": "t", "approval_url": FORM}).status_code == 422
    assert api.post("/api/alerts", headers=TOKEN, json={
        "kind": "drift", "text": "t", "approval_url": "javascript:alert(1)"}).status_code == 422


def test_closing_an_alert_keeps_the_first_answer(world, api):
    alert = api.post("/api/alerts", headers=TOKEN, json={
        "kind": "dead_letters", "text": "t", "approval_url": FORM}).json()["id"]

    for name in ("Nishant", "Someone else"):
        assert api.post(f"/api/alerts/{alert}/close", headers=TOKEN, json={"closed_by": name}).status_code == 200

    assert world.value("select closed_by from alerts") == "Nishant"
    assert api.post("/api/alerts/999/close", headers=TOKEN, json={"closed_by": "Nishant"}).status_code == 404


def test_alert_goes_to_slack_too(new_world):
    world = new_world(slack_webhook_url="https://hooks.slack.example/x")
    sent = []

    def slack(request):
        sent.append(json.loads(request.content))
        return httpx.Response(500 if len(sent) > 1 else 200)

    with TestClient(create_app(world.settings, http=httpx.Client(transport=httpx.MockTransport(slack)))) as api:
        alert = {"kind": "dead_letters", "text": "2 orders parked.", "approval_url": FORM}
        assert api.post("/api/alerts", headers=TOKEN, json=alert).status_code == 200
        assert api.post("/api/alerts", headers=TOKEN, json=alert).status_code == 200, "Slack must not stop an alert"

    assert "2 orders parked." in sent[0]["text"] and FORM in sent[0]["text"]


def test_migrate_adds_the_slack_column_to_older_tables(world, api):
    world.conn.execute("alter table alerts drop column in_slack")

    assert migrate(world.conn) is False

    assert api.post("/api/alerts", headers=TOKEN, json={
        "kind": "dead_letters", "text": "t", "approval_url": FORM}).status_code == 200
    assert world.value("select in_slack from alerts") is False


def test_slack_hears_of_an_outage_once_until_somebody_answers(new_world):
    world = new_world(slack_webhook_url="https://hooks.slack.example/x")
    sent, answers = [], [500, 200, 200, 200, 200]

    def slack(request):
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(answers[len(sent) - 1])

    with TestClient(create_app(world.settings, http=httpx.Client(transport=httpx.MockTransport(slack)))) as api:
        def raise_alert(text, kind="dead_letters"):
            return api.post("/api/alerts", headers=TOKEN, json={"kind": kind, "text": text, "approval_url": FORM}).json()["id"]

        first = raise_alert("1 order parked.")
        raise_alert("2 orders parked.")
        assert [text.split(".")[0] for text in sent] == ["1 order parked", "2 orders parked"], "Slack refused the first one"

        park_orders(world, 3)
        for count in range(3, 38):
            raise_alert(f"{count} orders parked.")
        assert len(sent) == 2
        assert api.get("/api/status").json()["alert"]["text"] == "37 orders parked.", "the page keeps up"

        raise_alert("1 record differs.", kind="drift")
        raise_alert("1 record differs.", kind="drift")
        assert len(sent) == 4, "the nightly check has its own message each night"

        # The form in the Slack message belongs to an alert that newer ones have replaced.
        assert api.post("/api/dead-letters/replay", headers=TOKEN,
                        json={"approved_by": "Nishant", "alert_id": first}).json() == {"events": 3}
        assert api.get("/api/status").json()["alert"] is None

        raise_alert("1 order parked.")
        assert len(sent) == 5, "the next outage is news again"


# Check, repair, backfill


def test_check_and_repair_through_the_api(world, api):
    world.shopify.place_orders(3)
    world.settle()
    world.http.delete("http://erp/_mock/orders/shopify:1002")

    found = api.post("/api/drift/run", headers=TOKEN).json()
    assert (found["orders_shopify"], found["orders_erp"], found["differences"]) == (3, 2, 1)
    alert = api.post("/api/alerts", headers=TOKEN, json={
        "kind": "drift", "text": "1 record differs.", "approval_url": FORM}).json()["id"]

    answer = api.post(f"/api/drift/{found['run_id']}/repair", headers=TOKEN,
                      json={"approved_by": "Nishant", "alert_id": alert})
    assert answer.json() == {"records": 1}
    world.settle()
    assert len(world.erp_orders()) == 3
    assert world.value("select status from alerts") == "closed"


def test_backfill_through_the_api(world, api):
    world.shopify.place_orders(3, silent=True)
    wanted = {"from": "2026-11-01", "to": "2026-11-30", "approved_by": "Nishant"}

    assert api.post("/api/backfill", headers=TOKEN, json=wanted | {"dry_run": True}).json() == {
        "create": 3, "update": 0, "unchanged": 0, "dry_run": True}
    assert world.events() == []
    assert api.post("/api/backfill", headers=TOKEN, json=wanted | {"dry_run": False}).json()["create"] == 3
    assert len(world.events()) == 3
    assert api.post("/api/backfill", headers=TOKEN, json=wanted | {"to": "2026-10-01", "dry_run": True}).status_code == 422
    assert api.post("/api/backfill", headers=TOKEN, json={"from": "2026-11-01", "to": "2026-11-30"}).status_code == 422


def test_check_says_so_when_a_side_is_down(world, api):
    world.erp_down = True

    answer = api.post("/api/drift/run", headers=TOKEN)

    assert answer.status_code == 502
    assert "erp" in answer.json()["detail"]


# Status


def test_status_follows_an_outage(world, api):
    status = api.get("/api/status").json()
    assert (status["demo"], status["orders"]["lost"], status["waiting"], status["alert"]) == (True, None, [], None)
    assert status["erp"]["ok"] is True

    world.shopify.place_orders(3)
    world.settle()
    park_orders(world, 60)
    status = api.get("/api/status").json()

    assert status["orders"] | {"counted_at": None} == {
        "shopify": None, "in_erp": 3, "lost": None, "moving": 0, "parked": 60, "needs_fix": 0, "counted_at": None}
    assert status["events"] == {"pending": 0, "parked": 60}
    assert status["erp"]["ok"] is False
    assert len(status["waiting"]) == 50
    newest = status["waiting"][0]
    assert (newest["name"], newest["tries"], newest["text"], newest["parked"]) == (
        "#1063", 3, "The ERP is not answering", True)
    assert "buyer" not in json.dumps(status), "the page has no use for customer data"


def test_status_knows_which_orders_need_a_fix(world, api):
    world.shopify.place_order({"NEW-1": 1})
    world.shopify._order_body = lambda number: {"email": "buyer@example.com"}
    world.shopify.place_order({"SKU-001": 1})
    world.settle()

    status = api.get("/api/status").json()

    assert (status["orders"]["parked"], status["orders"]["needs_fix"]) == (2, 2)
    assert {row["reason"] for row in status["waiting"]} == {"unknown_sku", "validation"}
    assert "buyer@example.com" not in json.dumps(status)


def test_status_tells_open_alerts_from_orders_left_parked(world, api):
    park_orders(world, 1)
    notified = []
    http = n8n(notified)
    tick(world, http)
    alert = api.post("/api/alerts", headers=TOKEN, json={
        "kind": "dead_letters", "text": "1 order parked.", "approval_url": FORM}).json()["id"]
    status = api.get("/api/status").json()
    assert (status["alert"]["approval_url"], status["left_parked"]) == (FORM, None)

    api.post(f"/api/alerts/{alert}/close", headers=TOKEN, json={"closed_by": "Nishant"})
    status = api.get("/api/status").json()
    assert (status["alert"], status["left_parked"]["by"]) == (None, "Nishant")

    assert api.post("/api/dead-letters/ask").json() == {"events": 1}
    assert api.get("/api/status").json()["left_parked"] is None
    tick(world, http)
    assert len(notified) == 2


def test_status_reports_the_last_check_and_activity(world, api):
    world.shopify.place_orders(2, silent=True)
    world.bootstrap()
    world.settle()
    api.post("/api/drift/run", headers=TOKEN)

    status = api.get("/api/status").json()

    assert {key: status["check"][key] for key in ("orders_shopify", "orders_erp", "skus", "differences")} == {
        "orders_shopify": 2, "orders_erp": 2, "skus": 80, "differences": 0}
    assert status["activity"]["text"] == "First load queued 2 orders"


def test_status_says_how_much_of_the_last_check_matched(world, api):
    world.shopify.place_orders(5)
    world.settle()
    world.http.delete("http://erp/_mock/orders/shopify:1001")
    world.http.patch("http://erp/_mock/orders/shopify:1002", json={"total": "1", "currency": "EUR"})
    world.shopify.set_stock("SKU-080", 3, silent=True)
    run = api.post("/api/drift/run", headers=TOKEN).json()["run_id"]

    check = api.get("/api/status").json()["check"]
    assert (check["orders_shopify"], check["order_differences"], check["stock_differences"]) == (5, 2, 1)
    assert check["repair_approved"] is False

    api.post(f"/api/drift/{run}/repair", headers=TOKEN, json={"approved_by": "Nishant"})
    assert api.get("/api/status").json()["check"]["repair_approved"] is True


def test_status_names_parked_stock_updates(world, api):
    world.shopify.unstock("SKU-009")
    world.erp.set_stock("SKU-009", 1)
    world.settle()

    status = api.get("/api/status").json()

    assert status["orders"]["parked"] == 0
    assert status["parked_stock"] == {
        "count": 1, "newest": [{"sku": "SKU-009", "text": "The item is not stocked at this location"}]}
    assert status["backfill_url"] == "http://localhost:5678/form/backfill"


# Housekeeping


def n8n(received, status=200):
    def answer(request):
        assert request.headers["Authorization"] == "Bearer hub-token"
        received.append(str(request.url))
        return httpx.Response(status)
    return httpx.Client(transport=httpx.MockTransport(answer))


def tick(world, http, quiet=True):
    """One round of the loop. quiet: the last dead letter came in long enough ago."""
    if quiet:
        world.conn.execute("update events set finished_at = finished_at - interval '3 seconds' where status = 'dead'")
    housekeeping.tick(world.conn, world.shopify_client, world.erp_client, http, world.settings)


def test_alert_is_sent_once_for_all_dead_letters(world):
    received = []
    park_orders(world, 5)

    tick(world, n8n(received), quiet=False)
    assert received == [], "more may be on their way"
    tick(world, n8n(received))
    tick(world, n8n(received))

    assert received == [world.settings.n8n_alert_url]
    assert world.value("select count(*) from events where status = 'dead' and notified_at is null") == 0


def test_alert_does_not_wait_for_quiet_longer_than_a_minute(world):
    received = []
    park_orders(world, 2)
    world.conn.execute("update events set finished_at = finished_at - interval '61 seconds' where id = (select min(id) from events)")

    tick(world, n8n(received), quiet=False)

    assert len(received) == 1


def test_alert_is_tried_again_until_n8n_accepts_it(world):
    received = []
    park_orders(world, 1)

    with pytest.raises(housekeeping.TickFailed):
        tick(world, n8n(received, status=404))
    assert world.value("select notified_at from events where status = 'dead'") is None
    tick(world, n8n(received))

    assert len(received) == 2
    assert world.value("select notified_at from events where status = 'dead'") is not None


def test_no_alert_address_means_no_alerts(new_world):
    world = new_world(n8n_alert_url="")
    received = []
    park_orders(world, 1)

    tick(world, n8n(received))

    assert received == []


def test_probe_notices_that_the_erp_is_back(world):
    world.erp_down = True
    world.shopify.place_order({"SKU-001": 1})
    world.settle()
    [down] = world.query("select * from endpoints")
    assert (down.name, down.ok) == ("erp", False)

    tick(world, n8n([]))
    assert world.query("select * from endpoints") == [down], "since must not move while nothing changes"
    world.erp_down = False
    tick(world, n8n([]))

    [up] = world.query("select * from endpoints")
    assert (up.ok, up.last_error) == (True, None)
    assert up.since > down.since
    assert world.value("select count(*) from events where status = 'dead'") == 1, "only a person replays"


def test_outage_starts_with_the_first_failure(world):
    world.erp_down = True
    world.shopify.place_order({"SKU-001": 1})
    world.send(world.webhooks("orders/"))
    world.step()
    since = world.value("select since from endpoints")

    world.settle()

    assert world.events("order:%")[0].attempts == 3
    assert world.value("select since from endpoints") == since


def test_probe_covers_shopify_too(world, monkeypatch):
    world.erp.set_stock("SKU-001", 9)
    world.erp.deliver(world.http)
    monkeypatch.setattr(world.shopify, "_graphql", lambda request: httpx.Response(503))
    world.step()
    assert world.query("select name, ok from endpoints") == [("shopify", False)]

    monkeypatch.undo()
    tick(world, n8n([]))

    assert world.query("select name, ok from endpoints") == [("shopify", True)]


def test_one_failing_job_does_not_stop_the_others(world, monkeypatch):
    world.shopify.place_order({"SKU-001": 1})
    world.send(world.webhooks("orders/"))
    queue.claim(world.conn, 60)
    world.conn.execute("update events set lease_until = now() - interval '1 second'")
    monkeypatch.setattr(world.shopify, "_graphql", lambda request: httpx.Response(503))

    with pytest.raises(housekeeping.TickFailed, match="count_orders"):
        tick(world, n8n([]))

    assert world.outcomes() == [("pending", None)], "the expired lease was still taken back"


def test_old_payloads_are_emptied_but_dead_ones_kept(world):
    world.shopify.place_order({"SKU-001": 1})
    world.settle()
    world.shopify.place_order({"NEW-1": 1})
    world.settle()
    world.conn.execute("update events set finished_at = finished_at - interval '31 days'")
    world.shopify.place_order({"SKU-002": 1})
    world.settle()

    housekeeping.empty_payloads(world.conn, world.settings)

    held = {event.entity: event.payload != {} for event in world.events("order:%")}
    assert held == {"order:1001": False, "order:1002": True, "order:1003": True}


def test_only_one_process_keeps_house(world):
    with psycopg.connect(world.url, autocommit=True) as first, psycopg.connect(world.url, autocommit=True) as second:
        assert housekeeping.take_turn(first) is True
        assert housekeeping.take_turn(second) is False
        first.close()
        deadline = time.monotonic() + 10  # Postgres frees the lock when it notices the closed connection.
        while not housekeeping.take_turn(second):
            assert time.monotonic() < deadline


# The worker process


def test_worker_process_handles_events_and_stops_when_told(world):
    stop = Event()
    thread = Thread(target=worker.run, args=(world.settings, stop), kwargs={"http": world.http})
    thread.start()
    try:
        world.shopify.place_orders(10)
        for _ in range(500):
            world.deliver()
            if len(world.erp_orders()) == 10 and world.open_events() == 0 and not world.erp.waiting():
                break
            stop.wait(0.02)
    finally:
        stop.set()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert len(world.erp_orders()) == 10


def test_worker_survives_a_lost_database_connection(world):
    name = f"worker {uuid4()}"
    world.settings.database_url = make_conninfo(world.url, application_name=name)
    stop = Event()
    thread = Thread(target=worker.run, args=(world.settings, stop), kwargs={"http": world.http})
    thread.start()
    try:
        stop.wait(0.3)
        ended = world.conn.execute(
            "select pg_terminate_backend(pid) from pg_stat_activity where application_name = %s", (name,)).fetchall()
        assert len(ended) == world.settings.worker_threads + 1
        world.shopify.place_order({"SKU-001": 1})
        for _ in range(500):
            world.deliver()
            if world.erp_orders():
                break
            stop.wait(0.02)
    finally:
        stop.set()
        thread.join(timeout=10)

    assert len(world.erp_orders()) == 1


# Command line


@pytest.fixture
def command(world, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", world.url)
    monkeypatch.setattr("hub.__main__.connect_clients", lambda settings: (world.shopify_client, world.erp_client))

    def run(*arguments):
        main(list(arguments))
        return capsys.readouterr().out
    return run


def test_command_line_covers_an_outage(world, command):
    world.shopify.place_orders(3, silent=True)
    assert "3 orders to create" in command("bootstrap")
    assert world.events() == []
    assert "Queued 3 orders" in command("bootstrap", "--apply")
    world.settle()
    park_orders(world, 2)

    shown = command("status")
    assert "2 parked" in shown and "3 in the ERP" in shown
    assert "Released 2 events" in command("replay", "--by", "you")
    world.settle()
    assert "0 parked" in command("status")
    assert "No differences" in command("drift")
    assert "0 to create, 0 to update, 5 unchanged" in command(
        "backfill", "--from", "2026-11-01", "--to", "2026-11-30", "--by", "you")


def test_command_line_counts_one_difference_in_the_singular(world, command):
    world.shopify.place_orders(2)
    world.settle()
    world.http.delete("http://erp/_mock/orders/shopify:1001")
    assert "1 record differs." in command("drift")

    world.http.delete("http://erp/_mock/orders/shopify:1002")
    assert "2 records differ." in command("drift")


def test_command_line_creates_missing_subscriptions_only(world, command):
    url = "https://hub.example/webhooks/shopify"

    assert "Created 4" in command("subscribe", "--url", url)
    assert "Created 0" in command("subscribe", "--url", url)
    topics = [row["topic"] for row in world.shopify.db.execute("select topic from subscriptions order by topic")]
    assert topics == ["INVENTORY_LEVELS_UPDATE", "ORDERS_CANCELLED", "ORDERS_CREATE", "ORDERS_UPDATED"]


def test_command_line_reports_a_side_that_is_down(world, command):
    world.erp_down = True

    with pytest.raises(SystemExit, match="erp"):
        command("drift")
