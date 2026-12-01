"""Live demonstration + benchmark used for the submission's Results section.

Starts the real API on a throw-away database, drives it over HTTP, and writes
demo/results.json and demo/results.md.
"""
from __future__ import annotations

import datetime as dt
import json
import socket
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings          # noqa: E402
from app.db import connect               # noqa: E402
from app.main import create_app          # noqa: E402

OUT = Path(__file__).resolve().parent
TMP = OUT / "run"
TMP.mkdir(parents=True, exist_ok=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.app = create_app(settings)
        self.port = free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                           log_level="critical", access_log=False, lifespan="on")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        self.base = f"http://127.0.0.1:{self.port}"
        self.client = httpx.Client(base_url=self.base, timeout=60)

    def close(self) -> None:
        self.client.close()
        self.server.should_exit = True
        self.thread.join(timeout=10)


def body(ref, qty=500):
    return {
        "client_reference": ref,
        "source_system": "ERP",
        "buyer_id": "BUY-204",
        "supplier_id": "SUP-1001",
        "currency": "INR",
        "requested_delivery_date": (dt.date.today() + dt.timedelta(days=10)).isoformat(),
        "notes": "Month-end replenishment",
        "lines": [
            {"sku": "BOLT-M8-30", "description": "Hex bolt M8 x 30 mm", "quantity": qty, "unit_price_cents": 450},
            {"sku": "NUT-M8", "description": "Hex nut M8", "quantity": qty, "unit_price_cents": 180},
        ],
    }


def percentile(values, p):
    values = sorted(values)
    if not values:
        return 0.0
    k = max(0, min(len(values) - 1, int(round((p / 100) * (len(values) - 1)))))
    return values[k]


def db_counts(path):
    conn = connect(path)
    try:
        tables = ("purchase_orders", "po_lines", "outbox", "idempotency_records", "audit_log")
        counts = {t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"] for t in tables}
        counts["po_numbers"] = [
            r["po_number"] for r in conn.execute("SELECT po_number FROM purchase_orders ORDER BY seq")
        ]
    finally:
        conn.close()
    return counts


def main() -> None:
    results = {}
    path = str(TMP / "demo.db")
    for f in TMP.glob("demo.db*"):
        f.unlink()
    log = str(TMP / "demo-outbox.log")
    Path(log).unlink(missing_ok=True)

    settings = Settings(
        db_path=path,
        webhook_log_path=log,
        rate_limit_per_second=0,
        outbox_poll_seconds=0.05,
        outbox_backoff_base=0.05,
        outbox_max_attempts=4,
        busy_timeout_ms=30_000,
    )
    srv = Server(settings)
    c = srv.client

    # A. happy path + retries -------------------------------------------------
    r1 = c.post("/api/v1/purchase-orders", json=body("ERP-778812"))
    r2 = c.post("/api/v1/purchase-orders", json=body("ERP-778812"))
    r3 = c.post("/api/v1/purchase-orders", json=body("ERP-778812"))
    results["retry_sequence"] = {
        "statuses": [r1.status_code, r2.status_code, r3.status_code],
        "po_numbers": [r1.json()["po_number"]] * 3,
        "replay_flags": [r.json()["idempotent_replay"] for r in (r1, r2, r3)],
        "total_amount": r1.json()["total_amount"],
        "row_count_after": db_counts(path)["purchase_orders"],
    }

    # B. key reuse with a different payload ----------------------------------
    changed = body("ERP-778812", qty=501)
    r = c.post("/api/v1/purchase-orders", json=changed)
    results["key_reuse_conflict"] = {"status": r.status_code, "code": r.json()["code"]}

    # C. 200 concurrent identical retries ------------------------------------
    body_c = body("ERP-STORM-2026")
    before_storm = db_counts(path)
    with ThreadPoolExecutor(max_workers=100) as pool:
        t0 = time.perf_counter()
        responses = list(pool.map(lambda _: c.post("/api/v1/purchase-orders", json=body_c), range(200)))
        elapsed_c = time.perf_counter() - t0
    numbers = {r.json()["po_number"] for r in responses}
    counts = db_counts(path)
    results["retry_storm"] = {
        "requests": len(responses),
        "http_201": sum(1 for r in responses if r.status_code == 201),
        "other_statuses": sorted({r.status_code for r in responses if r.status_code != 201}),
        "distinct_po_numbers": len(numbers),
        "replays": sum(1 for r in responses if r.json().get("idempotent_replay")),
        "elapsed_s": round(elapsed_c, 3),
        "throughput_rps": round(len(responses) / elapsed_c, 1),
        "po_rows_created": counts["purchase_orders"] - before_storm["purchase_orders"],
        "line_rows_created": counts["po_lines"] - before_storm["po_lines"],
    }

    # D. 200 concurrent distinct orders --------------------------------------
    latencies = []
    errors = []

    def one(i):
        t = time.perf_counter()
        resp = c.post("/api/v1/purchase-orders", json=body(f"ERP-BENCH-{i}"))
        latencies.append(time.perf_counter() - t)
        if resp.status_code != 201:
            errors.append((resp.status_code, resp.json().get("code")))
        return resp

    before = db_counts(path)["purchase_orders"]
    with ThreadPoolExecutor(max_workers=100) as pool:
        t0 = time.perf_counter()
        responses = list(pool.map(one, range(200)))
        elapsed_d = time.perf_counter() - t0
    after = db_counts(path)["purchase_orders"]
    results["distinct_load"] = {
        "requests": len(responses),
        "created": after - before,
        "errors": errors[:5],
        "elapsed_s": round(elapsed_d, 3),
        "throughput_rps": round(len(responses) / elapsed_d, 1),
        "latency_ms_p50": round(percentile(latencies, 50) * 1000, 1),
        "latency_ms_p95": round(percentile(latencies, 95) * 1000, 1),
        "latency_ms_max": round(max(latencies) * 1000, 1),
    }

    # D2. sequential latency (no queueing behind other clients) -------------
    seq_latencies = []
    for i in range(100):
        t = time.perf_counter()
        resp = c.post("/api/v1/purchase-orders", json=body(f"ERP-SEQ-{i}"))
        seq_latencies.append(time.perf_counter() - t)
        assert resp.status_code == 201, resp.text
    results["sequential_load"] = {
        "requests": 100,
        "latency_ms_p50": round(percentile(seq_latencies, 50) * 1000, 1),
        "latency_ms_p95": round(percentile(seq_latencies, 95) * 1000, 1),
        "mean_rps": round(100 / sum(seq_latencies), 1),
    }

    # E. fault injection after lines are written ----------------------------
    srv.close()
    fault_settings = replace(settings, enable_fault_injection=True, fault_stage="after_lines")
    srv = Server(fault_settings)
    c = srv.client
    before_crash = db_counts(path)
    rf = c.post("/api/v1/purchase-orders", json=body("ERP-CRASH-1"))
    crash_counts = db_counts(path)
    srv.close()

    srv = Server(replace(settings, enable_fault_injection=False))
    c = srv.client
    rr = c.post("/api/v1/purchase-orders", json=body("ERP-CRASH-1"))
    results["mid_write_failure"] = {
        "failed_status": rf.status_code,
        "failed_code": rf.json()["code"],
        "rows_written_by_failed_request": {
            k: crash_counts[k] - before_crash[k]
            for k in ("purchase_orders", "po_lines", "outbox", "idempotency_records", "audit_log")
        },
        "retry_status": rr.status_code,
        "retry_po_number": rr.json()["po_number"],
        "rows_created_by_retry": db_counts(path)["purchase_orders"] - before_crash["purchase_orders"],
    }

    # F. outbox outage + retry ----------------------------------------------
    srv.close()
    srv = Server(replace(settings, webhook_fail_times=3))
    c = srv.client
    ro = c.post("/api/v1/purchase-orders", json=body("ERP-OUTBOX-DEMO"))
    deadline = time.time() + 15
    attempts, state = 0, "PENDING"
    while time.time() < deadline:
        conn = connect(settings.db_path)
        try:
            row = conn.execute(
                "SELECT attempts, status FROM outbox WHERE aggregate_id = ?", (ro.json()["po_number"],)
            ).fetchone()
        finally:
            conn.close()
        attempts, state = row["attempts"], row["status"]
        if state == "SENT":
            break
        time.sleep(0.05)
    stats = c.get("/healthz").json()["outbox"]
    deliveries = Path(log).read_text().strip().splitlines()
    results["outbox_outage"] = {
        "po_status": ro.status_code,
        "attempts_before_success": attempts,
        "final_state": state,
        "deliveries": len([d for d in deliveries if ro.json()["po_number"] in d]),
        "outbox_health": stats,
    }

    # G. error catalogue probe ----------------------------------------------
    probes = {}

    def probe(name, resp):
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        probes[name] = {"status": resp.status_code, "code": payload.get("code"), "retryable": payload.get("retryable")}

    probe("validation", c.post("/api/v1/purchase-orders", json={**body("ERP-ERR-1"), "currency": "XYZ"}))
    probe("supplier_missing", c.post("/api/v1/purchase-orders", json={**body("ERP-ERR-2"), "supplier_id": "SUP-9999"}))
    probe("po_missing", c.get("/api/v1/purchase-orders/PO-2026-000000"))
    probe("malformed_json", c.post("/api/v1/purchase-orders", content=b"{", headers={"Content-Type": "application/json"}))
    probe("wrong_media", c.post("/api/v1/purchase-orders", content=b"x", headers={"Content-Type": "text/plain"}))
    probe("route_missing", c.get("/api/v1/nope"))
    probe("bad_cursor", c.get("/api/v1/purchase-orders", params={"cursor": "zzz"}))
    probe("same_key_new_payload", c.post("/api/v1/purchase-orders", json=body("ERP-778812", qty=777)))
    po = results["retry_sequence"]["po_numbers"][0]
    probe("stale_version_ok", c.post(f"/api/v1/purchase-orders/{po}/submit", json={}))
    probe("stale_version", c.post(f"/api/v1/purchase-orders/{po}/submit", json={"expected_version": 1}))
    results["error_probes"] = probes

    # H. keyless dedupe ------------------------------------------------------
    keyless = body(None)
    keyless.pop("client_reference")
    k1 = c.post("/api/v1/purchase-orders", json=keyless)
    k2 = c.post("/api/v1/purchase-orders", json=keyless)
    results["keyless_dedupe"] = {
        "mode": k1.json()["dedupe"]["mode"],
        "review_required": k1.json()["dedupe"]["review_required"],
        "same_po": k1.json()["po_number"] == k2.json()["po_number"],
        "second_replay": k2.json()["idempotent_replay"],
    }

    # I. rate limit ----------------------------------------------------------
    srv.close()
    rl = replace(settings, rate_limit_per_second=2.0, rate_limit_burst=2)
    srv = Server(rl)
    c = srv.client
    statuses = [c.post("/api/v1/purchase-orders", json=body(f"ERP-RL-{i}")).status_code for i in range(6)]
    last = c.post("/api/v1/purchase-orders", json=body("ERP-RL-X"))
    results["rate_limit"] = {
        "statuses": statuses,
        "last_code": last.json().get("code"),
        "retry_after": last.headers.get("retry-after"),
    }

    srv.close()

    # persist ----------------------------------------------------------------
    (OUT / "results.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=2))
    print(f"\nWrote {OUT / 'results.json'}")


if __name__ == "__main__":
    main()
