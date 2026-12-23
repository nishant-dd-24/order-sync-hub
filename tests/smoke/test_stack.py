"""The whole story against the running containers: pytest -m stack tests/smoke, after `make reset up`.

The tests build on each other and run in this order.
"""

import subprocess
import time
from pathlib import Path

import httpx
import psycopg
import pytest

from hub.config import Settings

pytestmark = pytest.mark.stack

ROOT = Path(__file__).parent.parent.parent
SETTINGS = Settings(_env_file=ROOT / ".env")
TOKEN = {"Authorization": f"Bearer {SETTINGS.hub_token}"}
HUB, SHOP, ERP, N8N = (f"http://localhost:{port}" for port in (8000, 8001, 8002, 5678))

http = httpx.Client(timeout=30, follow_redirects=True)


def make(*targets):
    subprocess.run(["make", *targets], cwd=ROOT, check=True, capture_output=True, timeout=240)


def status():
    return http.get(f"{HUB}/api/status").raise_for_status().json()


def shop():
    return http.get(f"{SHOP}/_mock/state").raise_for_status().json()


def erp():
    return http.get(f"{ERP}/_mock/state").raise_for_status().json()


def wait_for(what, check, seconds=60):
    """Return what check returns as soon as it is true."""
    deadline = time.monotonic() + seconds
    while not (result := check()):
        assert time.monotonic() < deadline, f"waited {seconds} s for: {what}\n{status()}"
        time.sleep(0.2)
    return result


def query(statement):
    with psycopg.connect(SETTINGS.database_url) as conn:
        return conn.execute(statement).fetchall()


def quiet():
    """Nothing is on its way, in either direction."""
    return status()["events"]["pending"] == 0 and shop()["outbox"] == 0 and erp()["outbox"] == 0


def assert_stock_is_equal():
    wait_for("quiet", quiet)
    assert shop()["stock"] == erp()["stock"]


def answer(alert, decision, name="Nishant"):
    """Fill in the form behind an alert, as a person would."""
    page = http.get(alert["approval_url"])
    assert page.status_code == 200
    assert decision in page.text
    sent = http.post(alert["approval_url"], files={"field-0": (None, name), "field-1": (None, decision)})
    assert sent.status_code == 200, sent.text


def run_check():
    """Start the nightly check through n8n and return its result."""
    [[last]] = query("select coalesce(max(id), 0) from drift_runs")
    make("drift")
    wait_for("the check", lambda: query(f"select 1 from drift_runs where id > {last} and finished_at is not null"))
    return status()["check"]


@pytest.fixture(scope="module", autouse=True)
def workflows_are_published():
    """n8n needs a few seconds to pick up what n8n-init published."""
    for name in ("dead-letters", "drift-check"):
        wait_for(f"the webhook {name}", lambda: http.post(f"{N8N}/webhook/{name}").status_code == 403)
    wait_for("the backfill form", lambda: http.get(f"{N8N}/form/backfill").status_code == 200)


def test_1_first_load_and_one_order():
    make("load")
    assert erp()["orders"] == 462
    assert_stock_is_equal()

    make("order")
    assert erp()["orders"] == 463


def test_2_outage_parks_orders_and_raises_one_alert():
    make("outage", "sale")

    wait_for("the order count", lambda: status()["orders"]["shopify"] == 500)
    now = status()
    assert (now["orders"]["parked"], now["orders"]["lost"], now["erp"]["ok"]) == (37, 0, False)
    alert = wait_for("the alert", lambda: status()["alert"])
    assert alert["text"] == "37 orders parked. The ERP is not answering."
    assert query("select count(*) from alerts") == [(1,)]


def test_3_approved_replay_brings_every_order_over_once():
    make("restore")
    wait_for("the ERP to be marked up", lambda: status()["erp"]["ok"])
    assert status()["orders"]["parked"] == 37, "nothing is released before a person says so"

    answer(status()["alert"], "Replay all")

    wait_for("37 orders", lambda: erp()["orders"] == 500)
    assert_stock_is_equal()
    assert erp()["writes"] == 500
    assert status()["orders"]["parked"] == 0
    assert query("select status, closed_by from alerts") == [("closed", "Nishant")]
    assert query("select detail -> 'events' from audit_log where actor = 'Nishant' and action = 'replay'") == [(37,)]


def test_4_nightly_check_finds_and_repairs_tampering():
    clean = run_check()
    assert [clean[key] for key in ("orders_shopify", "orders_erp", "skus", "differences")] == [500, 500, 80, 0]

    make("tamper")
    assert run_check()["differences"] == 5
    alert = wait_for("the alert", lambda: status()["check_alert"])
    assert alert["text"] == "5 records differ between Shopify and the ERP."
    answer(alert, "Leave as is")
    wait_for("the alert to close", lambda: status()["check_alert"] is None)
    assert query("select count(*) from audit_log where action = 'repair'") == [(0,)]

    assert run_check()["differences"] == 5, "nothing was repaired without a yes"
    alert = wait_for("a new alert", lambda: status()["check_alert"])
    answer(alert, "Repair all")
    wait_for("the repair", lambda: status()["check_alert"] is None)
    wait_for("quiet", quiet)
    assert run_check()["differences"] == 0
    assert_stock_is_equal()


def test_5_orders_left_parked_can_be_asked_about_again():
    make("outage", "order")
    first = wait_for("the alert", lambda: status()["alert"])
    assert first["text"] == "1 order parked. The ERP is not answering."

    answer(first, "Leave parked")
    wait_for("the alert to close", lambda: status()["alert"] is None)
    now = status()
    assert (now["orders"]["parked"], now["left_parked"]["by"]) == (1, "Nishant")

    make("restore")
    assert http.post(f"{HUB}/api/dead-letters/ask").json() == {"events": 1}
    second = wait_for("a new alert", lambda: status()["alert"])
    assert second["approval_url"] != first["approval_url"]
    answer(second, "Replay all")
    wait_for("the last order", lambda: erp()["orders"] == 501)
    assert_stock_is_equal()
    assert status()["events"]["parked"] == 0


def send_backfill_form(first, last, expected):
    """Fill in the backfill form and wait until its last page says what is expected."""
    sent = http.post(f"{N8N}/form/backfill", files={
        "field-0": (None, first), "field-1": (None, last), "field-2": (None, "Nishant"), "field-3": (None, "Preview")})
    assert sent.status_code == 200, sent.text
    waiting = sent.json()["formWaitingUrl"]
    wait_for(expected, lambda: expected in http.get(waiting).text)


def test_6_backfill_form_previews():
    send_backfill_form("2026-11-01", "2026-11-30", "0 to create, 0 to update, 501 unchanged")
    [[detail]] = query("select detail from audit_log where action = 'backfill'")
    assert detail | {"dry_run": True} == {
        "from": "2026-11-01", "to": "2026-11-30", "create": 0, "update": 0, "unchanged": 501, "dry_run": True}

    send_backfill_form("2026-11-30", "2026-11-01", "The hub did not accept this")


def test_7_doors_are_shut():
    for method, path in [
        ("GET", "/api/dead-letters/summary"), ("POST", "/api/dead-letters/replay"), ("POST", "/api/alerts"),
        ("POST", "/api/alerts/1/close"), ("POST", "/api/drift/run"), ("POST", "/api/drift/1/repair"),
        ("POST", "/api/backfill"),
    ]:
        assert http.request(method, f"{HUB}{path}", json={}).status_code == 401, path
    for name in ("dead-letters", "drift-check"):
        assert http.post(f"{N8N}/webhook/{name}").status_code == 403
        assert http.post(f"{N8N}/webhook/{name}", headers={"Authorization": "Bearer wrong"}).status_code == 403
