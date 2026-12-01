"""End-to-end tests against a real uvicorn server and a real SQLite file.

Each test gets a fresh database. Concurrency tests use real parallel HTTP
requests so they exercise the same code path a month-end retry storm hits.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app.db import connect
from tests.helpers import BASE, expected_total, po_body


def create(client, body, **params):
    return client.post("/api/v1/purchase-orders", json=body, params=params)


# ------------------------------------------------------------------ happy path
def test_create_returns_server_computed_po(api):
    client, _ = api
    body = po_body()
    r = create(client, body)

    assert r.status_code == 201, r.text
    data = r.json()
    assert data["po_number"].startswith("PO-")
    assert data["status"] == "DRAFT"
    assert data["version"] == 1
    assert data["idempotent_replay"] is False
    assert data["total_amount_cents"] == expected_total(body)
    assert data["total_amount"] == f"{expected_total(body) / 100:.2f}"
    assert data["line_count"] == 2
    assert data["dedupe"] == {
        "mode": "client_reference",
        "key": "ERP-778812",
        "matched_existing": False,
        "review_required": False,
    }
    assert r.headers["location"] == f"/api/v1/purchase-orders/{data['po_number']}"
    assert r.headers["x-idempotent-replay"] == "false"
    assert r.headers["x-trace-id"]

    got = client.get(r.headers["location"])
    assert got.status_code == 200
    assert got.json()["lines"][1]["line_total_cents"] == 500 * 180


def test_client_sent_total_is_verified_not_trusted(api):
    client, _ = api
    body = po_body()
    body["total_amount_cents"] = expected_total(body) - 1
    r = create(client, body)
    assert r.status_code == 422
    assert r.json()["code"] == "AMOUNT_MISMATCH"


def test_get_missing_po_returns_structured_404(api):
    client, _ = api
    r = client.get("/api/v1/purchase-orders/PO-2026-999999")
    assert r.status_code == 404
    err = r.json()
    assert err["code"] == "PO_NOT_FOUND"
    assert err["retryable"] is False
    assert err["next_action"]
    assert err["trace_id"] == r.headers["x-trace-id"]


# ------------------------------------------------------------- the duplicate bug
def test_retry_with_same_key_replays_and_does_not_create_a_second_po(api):
    client, _ = api
    body = po_body()

    first = create(client, body)
    second = create(client, body)
    third = create(client, body)

    assert first.status_code == second.status_code == third.status_code == 201
    assert first.json()["po_number"] == second.json()["po_number"] == third.json()["po_number"]
    assert first.json()["idempotent_replay"] is False
    assert second.json()["idempotent_replay"] is True
    assert third.json()["idempotent_replay"] is True
    assert second.headers["x-idempotent-replay"] == "true"

    listing = client.get("/api/v1/purchase-orders", params={"client_reference": "erp-778812"}).json()
    assert listing["count"] == 1


def test_key_is_normalised_for_case_and_whitespace(api):
    client, _ = api
    first = create(client, po_body("ERP-778812"))
    second = create(client, po_body(" erp-778812 "))
    assert first.json()["po_number"] == second.json()["po_number"]
    assert second.json()["idempotent_replay"] is True


def test_same_key_different_payload_is_rejected(api):
    client, _ = api
    create(client, po_body())
    changed = po_body()
    changed["lines"][0]["quantity"] = 501

    r = create(client, changed)
    assert r.status_code == 409
    err = r.json()
    assert err["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert err["retryable"] is False
    assert "NOT modified" in err["detail"]

    # the stored order is untouched
    listing = client.get("/api/v1/purchase-orders", params={"client_reference": "ERP-778812"}).json()
    assert listing["items"][0]["total_amount_cents"] == expected_total(po_body())


def test_header_less_client_can_use_body_key_only(api):
    """The ERP twist: no custom headers at all, key travels in the body."""
    client, _ = api
    body = po_body("ERP-CONTRACT-991")
    # explicitly send no Idempotency-Key and no unusual headers
    r1 = client.post("/api/v1/purchase-orders", json=body, headers={"Accept": "application/json"})
    r2 = client.post("/api/v1/purchase-orders", json=body, headers={"Accept": "application/json"})
    assert r1.json()["po_number"] == r2.json()["po_number"]
    assert r2.json()["idempotent_replay"] is True


def test_query_parameter_key_also_works(api):
    client, _ = api
    body = po_body(None)
    r1 = create(client, body, client_reference="ERP-QUERY-1")
    r2 = create(client, body, client_reference="ERP-QUERY-1")
    assert r1.json()["po_number"] == r2.json()["po_number"]
    assert r2.json()["idempotent_replay"] is True
    assert r1.json()["dedupe"]["key"] == "ERP-QUERY-1"


def test_mismatched_header_and_body_keys_are_rejected(api):
    client, _ = api
    r = client.post(
        "/api/v1/purchase-orders",
        json=po_body("ERP-BODY-1"),
        headers={"Idempotency-Key": "ERP-HEADER-1"},
    )
    assert r.status_code == 422
    assert r.json()["code"] == "CLIENT_REFERENCE_MISMATCH"


def test_keyless_identical_orders_are_merged_and_flagged_for_review(api):
    client, _ = api
    body = po_body(None)
    first = create(client, body)
    second = create(client, body)

    assert first.json()["dedupe"]["mode"] == "fingerprint"
    assert first.json()["dedupe"]["review_required"] is True
    assert second.json()["po_number"] == first.json()["po_number"]
    assert second.json()["dedupe"]["matched_existing"] is True

    listing = client.get("/api/v1/purchase-orders").json()
    assert listing["count"] == 1


def test_keyless_different_orders_are_both_created(api):
    client, _ = api
    a = create(client, po_body(None))
    body = po_body(None)
    body["lines"][0]["quantity"] = 999
    b = create(client, body)
    assert a.json()["po_number"] != b.json()["po_number"]


# ------------------------------------------------------------------ concurrency
def test_50_parallel_retries_create_exactly_one_po(api):
    client, app = api
    body = po_body("ERP-STORM-1")

    with ThreadPoolExecutor(max_workers=50) as pool:
        results = list(pool.map(lambda _: create(client, body), range(50)))

    assert {r.status_code for r in results} == {201}
    numbers = {r.json()["po_number"] for r in results}
    assert len(numbers) == 1
    assert sum(1 for r in results if r.json()["idempotent_replay"]) == 49

    listing = client.get("/api/v1/purchase-orders", params={"client_reference": "ERP-STORM-1"}).json()
    assert listing["count"] == 1

    conn = connect(app.state.settings.db_path)
    try:
        po_rows = conn.execute("SELECT COUNT(*) c FROM purchase_orders").fetchone()["c"]
        line_rows = conn.execute("SELECT COUNT(*) c FROM po_lines").fetchone()["c"]
        events = conn.execute(
            "SELECT COUNT(*) c FROM outbox WHERE event_type = 'purchase_order.created'"
        ).fetchone()["c"]
    finally:
        conn.close()
    assert (po_rows, line_rows, events) == (1, 2, 1)


def test_50_parallel_distinct_orders_are_all_saved_without_collision(api):
    client, _ = api
    with ThreadPoolExecutor(max_workers=50) as pool:
        results = list(pool.map(lambda i: create(client, po_body(f"ERP-BULK-{i}")), range(50)))

    assert {r.status_code for r in results} == {201}
    numbers = {r.json()["po_number"] for r in results}
    assert len(numbers) == 50
    listing = client.get("/api/v1/purchase-orders", params={"limit": 100}).json()
    assert listing["count"] == 50


# ------------------------------------------------------------------ transitions
def test_submit_then_repeat_is_naturally_idempotent(api):
    client, _ = api
    po = create(client, po_body()).json()["po_number"]

    first = client.post(f"/api/v1/purchase-orders/{po}/submit", json={})
    second = client.post(f"/api/v1/purchase-orders/{po}/submit", json={})

    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == "SUBMITTED"
    assert first.json()["version"] == 2
    assert first.json()["changed"] is True
    assert second.json()["changed"] is False
    assert second.json()["version"] == 2

    events = client.get(f"/api/v1/purchase-orders/{po}?include_history=true").json()
    assert [h["action"] for h in events["history"]] == ["CREATE", "SUBMIT"]


def test_stale_version_is_a_conflict(api):
    client, _ = api
    po = create(client, po_body()).json()["po_number"]
    client.post(f"/api/v1/purchase-orders/{po}/submit", json={})

    r = client.post(f"/api/v1/purchase-orders/{po}/submit", json={"expected_version": 1})
    assert r.status_code == 409
    assert r.json()["code"] == "VERSION_CONFLICT"
    assert "current version is 2" in r.json()["detail"]


def test_cancel_is_idempotent_and_terminal(api):
    client, _ = api
    po = create(client, po_body()).json()["po_number"]

    first = client.post(f"/api/v1/purchase-orders/{po}/cancel", json={"reason": "duplicate of paper PO"})
    second = client.post(f"/api/v1/purchase-orders/{po}/cancel", json={"reason": "duplicate of paper PO"})
    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == "CANCELLED"
    assert second.json()["changed"] is False

    r = client.post(f"/api/v1/purchase-orders/{po}/submit", json={})
    assert r.status_code == 409
    assert r.json()["code"] == "INVALID_STATE_TRANSITION"


def test_transition_retry_key_replays_stored_response(api):
    client, _ = api
    po = create(client, po_body()).json()["po_number"]
    body = {"client_reference": "SUBMIT-ATTEMPT-1", "expected_version": 1}

    first = client.post(f"/api/v1/purchase-orders/{po}/submit", json=body)
    second = client.post(f"/api/v1/purchase-orders/{po}/submit", json=body)
    assert first.status_code == second.status_code == 200
    assert second.json()["idempotent_replay"] is True
    assert second.json()["po_number"] == po


# -------------------------------------------------------------------- validation
@pytest.mark.parametrize(
    "mutate, field",
    [
        (lambda b: b.pop("supplier_id"), "supplier_id"),
        (lambda b: b.update(currency="XYZ"), "currency"),
        (lambda b: b["lines"][0].update(quantity=0), "lines[0].quantity"),
        (lambda b: b["lines"][0].update(quantity=1.5), "lines[0].quantity"),
        (lambda b: b.update(requested_delivery_date="2020-01-01"), "requested_delivery_date"),
        (lambda b: b["lines"].append(dict(b["lines"][0])), "body"),
        (lambda b: b.update(unexpected_field=1), "unexpected_field"),
        (lambda b: b.update(lines=[]), "lines"),
    ],
)
def test_validation_errors_are_field_level(api, mutate, field):
    client, _ = api
    body = po_body()
    mutate(body)
    r = create(client, body)
    assert r.status_code == 422, r.text
    err = r.json()
    assert err["code"] == "VALIDATION_ERROR"
    assert any(e["field"] == field for e in err["errors"])


def test_unknown_supplier_is_404(api):
    client, _ = api
    r = create(client, po_body(supplier_id="SUP-9999"))
    assert r.status_code == 404
    assert r.json()["code"] == "SUPPLIER_NOT_FOUND"


def test_malformed_json_is_400(api):
    client, _ = api
    r = client.post(
        "/api/v1/purchase-orders",
        content=b'{"source_system": "ERP", ',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
    assert r.json()["code"] == "MALFORMED_JSON"


def test_wrong_content_type_is_415(api):
    client, _ = api
    r = client.post("/api/v1/purchase-orders", content=b"x=1", headers={"Content-Type": "text/plain"})
    assert r.status_code == 415
    assert r.json()["code"] == "UNSUPPORTED_MEDIA_TYPE"


def test_oversized_body_is_413(api):
    client, _ = api
    body = po_body()
    body["notes"] = "x" * (300 * 1024)
    r = create(client, body)
    assert r.status_code == 413
    assert r.json()["code"] == "PAYLOAD_TOO_LARGE"


def test_unknown_route_and_method_are_structured(api):
    client, _ = api
    r = client.get("/api/v1/unknown")
    assert r.status_code == 404 and r.json()["code"] == "ROUTE_NOT_FOUND"
    r = client.put("/api/v1/purchase-orders")
    assert r.status_code == 405 and r.json()["code"] == "METHOD_NOT_ALLOWED"


# ------------------------------------------------------------------------ list
def test_list_filters_and_cursor_pagination(api):
    client, _ = api
    for i in range(5):
        create(client, po_body(f"ERP-PAGE-{i}"))

    page1 = client.get("/api/v1/purchase-orders", params={"limit": 2}).json()
    assert page1["count"] == 2
    assert page1["next_cursor"]

    page2 = client.get(
        "/api/v1/purchase-orders", params={"limit": 2, "cursor": page1["next_cursor"]}
    ).json()
    page3 = client.get(
        "/api/v1/purchase-orders", params={"limit": 2, "cursor": page2["next_cursor"]}
    ).json()
    seen = {p["po_number"] for p in page1["items"] + page2["items"] + page3["items"]}
    assert len(seen) == 5
    assert page3["next_cursor"] is None

    bad = client.get("/api/v1/purchase-orders", params={"cursor": "not-a-cursor"})
    assert bad.status_code == 400 and bad.json()["code"] == "INVALID_CURSOR"


def test_list_filter_by_status(api):
    client, _ = api
    po = create(client, po_body("ERP-FILTER-1")).json()["po_number"]
    client.post(f"/api/v1/purchase-orders/{po}/submit", json={})
    submitted = client.get("/api/v1/purchase-orders", params={"status": "SUBMITTED"}).json()
    drafts = client.get("/api/v1/purchase-orders", params={"status": "DRAFT"}).json()
    assert submitted["count"] == 1
    assert drafts["count"] == 0


# ----------------------------------------------------------- durability/restart
def test_idempotency_survives_a_process_restart(make_server):
    with make_server() as (client, _):
        first = create(client, po_body("ERP-RESTART-1")).json()

    with make_server() as (client, _):
        again = create(client, po_body("ERP-RESTART-1"))
        assert again.status_code == 201
        assert again.json()["po_number"] == first["po_number"]
        assert again.json()["idempotent_replay"] is True

        got = client.get(f"/api/v1/purchase-orders/{first['po_number']}")
        assert got.status_code == 200


def test_fault_after_lines_leaves_nothing_behind_and_retry_works(make_server):
    with make_server(enable_fault_injection=True, fault_stage="after_lines") as (client, app):
        r = create(client, po_body("ERP-CRASH-1"))
        assert r.status_code == 500
        assert r.json()["code"] == "INTERNAL_ERROR"
        conn = connect(app.state.settings.db_path)
        try:
            counts = {
                t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
                for t in ("purchase_orders", "po_lines", "outbox", "idempotency_records", "audit_log")
            }
        finally:
            conn.close()
        assert counts == {
            "purchase_orders": 0,
            "po_lines": 0,
            "outbox": 0,
            "idempotency_records": 0,
            "audit_log": 0,
        }

    with make_server(enable_fault_injection=False) as (client, _):
        r = create(client, po_body("ERP-CRASH-1"))
        assert r.status_code == 201
        listing = client.get("/api/v1/purchase-orders").json()
        assert listing["count"] == 1
        assert listing["items"][0]["line_count"] == 2


# --------------------------------------------------------------------- outbox
def test_outbox_retries_until_the_bridge_accepts(settings):
    # Build a dedicated app: the publisher is configured to fail twice first.
    from dataclasses import replace

    from tests.conftest import running

    s = replace(settings, webhook_fail_times=2)
    with running(s) as (base, app2):
        with httpx.Client(base_url=base, timeout=30.0) as c2:
            r = create(c2, po_body("ERP-OUTBOX-1"))
            assert r.status_code == 201
            deadline = time.time() + 10
            while time.time() < deadline:
                stats = c2.get("/healthz").json()["outbox"]
                if stats["sent"] == 1:
                    break
                time.sleep(0.05)
            assert stats == {"pending": 0, "sent": 1, "dead": 0, "delivered_by_this_process": 1}

            lines = open(app2.state.settings.webhook_log_path).read().strip().splitlines()
            assert len(lines) == 1
            event = json.loads(lines[0])
            assert event["event_type"] == "purchase_order.created"
            assert event["aggregate_id"] == r.json()["po_number"]

            conn = connect(app2.state.settings.db_path)
            try:
                row = conn.execute("SELECT attempts FROM outbox").fetchone()
            finally:
                conn.close()
            assert row["attempts"] == 3          # 2 failures + 1 success


# ----------------------------------------------------------------- rate limit
def test_rate_limit_returns_429_with_retry_after(make_server):
    with make_server(rate_limit_per_second=1.0, rate_limit_burst=1) as (client, _):
        first = create(client, po_body("ERP-RATE-1"))
        assert first.status_code == 201
        second = create(client, po_body("ERP-RATE-2"))
        assert second.status_code == 429
        assert second.json()["code"] == "RATE_LIMITED"
        assert int(second.headers["retry-after"]) >= 1


def test_retry_after_cancel_reports_the_current_state(api):
    """A replay must not resurrect a stale DRAFT snapshot of a cancelled PO."""
    client, _ = api
    po = create(client, po_body("ERP-CANCELLED-REPLAY")).json()["po_number"]
    client.post(f"/api/v1/purchase-orders/{po}/cancel", json={"reason": "buyer withdrew"})

    again = create(client, po_body("ERP-CANCELLED-REPLAY"))
    assert again.status_code == 201
    assert again.json()["po_number"] == po
    assert again.json()["idempotent_replay"] is True
    assert again.json()["status"] == "CANCELLED"
