"""End-to-end checks for po_service.py (22 checks).

Run: python test_po.py      (unittest, no third-party packages)
"""
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import po_service
from po_service import MAX_BODY, handle

TODAY = dt.date.today()
DELIVERY = (TODAY + dt.timedelta(days=30)).isoformat()


def make_body(ref="ERP-2026-11-0001", **over):
    body = {
        "client_ref": ref,
        "buyer_id": "B01",
        "supplier_id": "S9",
        "currency": "INR",
        "delivery_date": DELIVERY,
        "lines": [
            {"item_code": "BOLT-M8", "quantity": 100, "unit_price_minor": 1250},
            {"item_code": "NUT-M8", "quantity": 50, "unit_price_minor": 400},
        ],
    }
    body.update(over)
    return body


def call(method, path, query=None, body=None, ctype="application/json",
         headers=None, raw=None, fault=None):
    if raw is None:
        raw = b"" if body is None else json.dumps(body).encode()
    return handle(method, path, query or {}, raw, ctype, headers, fault)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="po-test-")
        po_service.DB_PATH = os.path.join(self.dir, "po.db")
        po_service.init_db()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def db(self):
        c = sqlite3.connect(po_service.DB_PATH)
        c.row_factory = sqlite3.Row
        return c

    def count(self, table):
        c = self.db()
        try:
            return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            c.close()

    # T1 ------------------------------------------------------------------
    def test_t01_create_returns_201_open(self):
        st, out, hdr = call("POST", "/v1/purchase-orders", body=make_body())
        self.assertEqual(st, 201)
        self.assertEqual(out["status"], "OPEN")
        self.assertFalse(out["replayed"])
        self.assertEqual(out["total_minor"], 145000)
        self.assertEqual(len(out["lines"]), 2)
        self.assertTrue(out["po_number"].startswith("PO-"))

    # T2 ------------------------------------------------------------------
    def test_t02_retry_same_key_replays(self):
        _, first, _ = call("POST", "/v1/purchase-orders", body=make_body())
        st, second, _ = call("POST", "/v1/purchase-orders", body=make_body())
        self.assertEqual(st, 200)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["po_number"], first["po_number"])

    # T3 ------------------------------------------------------------------
    def test_t03_one_po_two_lines_in_db(self):
        call("POST", "/v1/purchase-orders", body=make_body())
        call("POST", "/v1/purchase-orders", body=make_body())
        self.assertEqual(self.count("purchase_orders"), 1)
        self.assertEqual(self.count("po_lines"), 2)

    # T4 ------------------------------------------------------------------
    def test_t04_same_key_different_body_conflicts(self):
        call("POST", "/v1/purchase-orders", body=make_body())
        changed = make_body(lines=[{"item_code": "BOLT-M8", "quantity": 999,
                                    "unit_price_minor": 1250}])
        st, out, _ = call("POST", "/v1/purchase-orders", body=changed)
        self.assertEqual(st, 422)
        self.assertEqual(out["error"]["code"], "IDEMPOTENCY_KEY_REUSED")
        self.assertFalse(out["error"]["retryable"])
        self.assertEqual(self.count("purchase_orders"), 1)

    # T5 ------------------------------------------------------------------
    def test_t05_forty_parallel_duplicates_create_one_po(self):
        def fire(_):
            return call("POST", "/v1/purchase-orders", body=make_body())

        with ThreadPoolExecutor(max_workers=40) as pool:
            results = list(pool.map(fire, range(40)))

        statuses = [r[0] for r in results]
        numbers = {r[1].get("po_number") for r in results if r[0] in (200, 201)}
        self.assertEqual(statuses.count(201), 1, statuses)
        self.assertEqual(statuses.count(200), 39, statuses)
        self.assertEqual(len(numbers), 1)
        self.assertEqual(self.count("purchase_orders"), 1)
        self.assertEqual(self.count("po_lines"), 2)

    # T6 ------------------------------------------------------------------
    def test_t06_crash_after_header_then_retry(self):
        def boom(stage):
            self.assertEqual(stage, "after_header")
            raise RuntimeError("simulated crash")

        st, out, _ = call("POST", "/v1/purchase-orders", body=make_body(), fault=boom)
        self.assertEqual(st, 500)
        self.assertEqual(out["error"]["code"], "INTERNAL_ERROR")
        self.assertTrue(out["error"]["retryable"])
        self.assertEqual(self.count("purchase_orders"), 0)
        self.assertEqual(self.count("po_lines"), 0)
        c = self.db()
        try:
            row = c.execute("SELECT value FROM counters WHERE name='po'").fetchone()
            self.assertIn(row[0] if row else 0, (0, None))
        finally:
            c.close()

        # T6c: the retry creates the PO with the next gapless number.
        st, out, _ = call("POST", "/v1/purchase-orders", body=make_body())
        self.assertEqual(st, 201)
        self.assertEqual(out["po_number"], f"PO-{TODAY.year}-000001")
        self.assertEqual(self.count("purchase_orders"), 1)

    # T7 ------------------------------------------------------------------
    def test_t07_keyless_duplicate_is_deduped_by_content(self):
        keyless = make_body(ref=None)
        st1, first, _ = call("POST", "/v1/purchase-orders", body=keyless)
        st2, second, _ = call("POST", "/v1/purchase-orders", body=keyless)
        self.assertEqual(st1, 201)
        self.assertEqual(st2, 200)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["dedupe_mode"], "derived_from_content")
        self.assertEqual(second["po_number"], first["po_number"])
        other = make_body(ref=None, lines=[{"item_code": "WASHER-M8", "quantity": 10,
                                            "unit_price_minor": 50}])
        st3, third, _ = call("POST", "/v1/purchase-orders", body=other)
        self.assertEqual(st3, 201)
        self.assertNotEqual(third["po_number"], first["po_number"])

    # T8 ------------------------------------------------------------------
    def test_t08_erp_form_and_query_key_no_custom_header(self):
        body = make_body()
        raw = urlencode({"buyer_id": body["buyer_id"], "supplier_id": body["supplier_id"],
                         "currency": body["currency"], "delivery_date": body["delivery_date"],
                         "lines": json.dumps(body["lines"])}).encode()
        q = {"client_ref": "ERP-2026-11-0001"}
        st1, first, _ = call("POST", "/v1/purchase-orders", q, raw=raw,
                             ctype="application/x-www-form-urlencoded")
        st2, second, _ = call("POST", "/v1/purchase-orders", q, raw=raw,
                              ctype="application/x-www-form-urlencoded")
        self.assertEqual(st1, 201)
        self.assertEqual(st2, 200)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["po_number"], first["po_number"])
        self.assertEqual(self.count("purchase_orders"), 1)

    # T9 ------------------------------------------------------------------
    def test_t09_lookup_hit_and_miss(self):
        _, po, _ = call("POST", "/v1/purchase-orders", body=make_body())
        st, hit, _ = call("GET", "/v1/purchase-orders/lookup",
                          {"buyer_id": "B01", "client_ref": "ERP-2026-11-0001"})
        self.assertEqual(st, 200)
        self.assertEqual(hit["po_number"], po["po_number"])
        st, miss, _ = call("GET", "/v1/purchase-orders/lookup",
                           {"buyer_id": "B01", "client_ref": "ERP-2026-11-9999"})
        self.assertEqual(st, 404)
        self.assertEqual(miss["error"]["code"], "NOT_FOUND_BY_REF")

    # T10 -----------------------------------------------------------------
    def test_t10_bad_json_is_400(self):
        st, out, _ = call("POST", "/v1/purchase-orders", raw=b'{"buyer_id": ')
        self.assertEqual(st, 400)
        self.assertEqual(out["error"]["code"], "INVALID_JSON")

    # T11 -----------------------------------------------------------------
    def test_t11_validation_lists_each_bad_field(self):
        bad = {"buyer_id": "B01", "supplier_id": "S9", "currency": "inr",
               "delivery_date": "not-a-date", "lines": []}
        st, out, _ = call("POST", "/v1/purchase-orders", body=bad)
        self.assertEqual(st, 422)
        self.assertEqual(out["error"]["code"], "VALIDATION_FAILED")
        fields = {d["field"] for d in out["error"]["details"]}
        self.assertEqual(fields, {"currency", "delivery_date", "lines"})
        self.assertEqual(self.count("purchase_orders"), 0)

    # T12 -----------------------------------------------------------------
    def test_t12_delete_is_405_with_allow(self):
        st, out, hdr = call("DELETE", "/v1/purchase-orders")
        self.assertEqual(st, 405)
        self.assertEqual(out["error"]["code"], "METHOD_NOT_ALLOWED")
        self.assertIn("GET", hdr["Allow"])
        self.assertIn("POST", hdr["Allow"])

    # T13 -----------------------------------------------------------------
    def test_t13_unknown_po_is_404(self):
        st, out, _ = call("GET", "/v1/purchase-orders/PO-2026-999999")
        self.assertEqual(st, 404)
        self.assertEqual(out["error"]["code"], "PO_NOT_FOUND")

    # T14 -----------------------------------------------------------------
    def test_t14_unknown_route_is_404(self):
        st, out, _ = call("GET", "/v1/does-not-exist")
        self.assertEqual(st, 404)
        self.assertEqual(out["error"]["code"], "ROUTE_NOT_FOUND")

    # T15 -----------------------------------------------------------------
    def test_t15_cancel_twice_is_idempotent(self):
        _, po, _ = call("POST", "/v1/purchase-orders", body=make_body())
        st1, first, _ = call("POST", f"/v1/purchase-orders/{po['po_number']}/cancel",
                             body={"reason": "withdrawn"})
        st2, second, _ = call("POST", f"/v1/purchase-orders/{po['po_number']}/cancel",
                              body={"reason": "withdrawn"})
        self.assertEqual((st1, st2), (200, 200))
        self.assertEqual(first["status"], "CANCELLED")
        self.assertEqual(second["status"], "CANCELLED")
        self.assertTrue(second["already_cancelled"])
        self.assertEqual(first["cancel_reason"], "withdrawn")

    # T16 -----------------------------------------------------------------
    def test_t16_list_paginates_with_cursor(self):
        for i in range(3):
            call("POST", "/v1/purchase-orders", body=make_body(ref=f"ERP-2026-11-{i:04d}"))
        st1, page1, _ = call("GET", "/v1/purchase-orders", {"limit": "2"})
        self.assertEqual(st1, 200)
        self.assertEqual(len(page1["items"]), 2)
        self.assertIsNotNone(page1["next_cursor"])
        st2, page2, _ = call("GET", "/v1/purchase-orders",
                             {"limit": "2", "cursor": page1["next_cursor"]})
        self.assertEqual(st2, 200)
        self.assertEqual(len(page2["items"]), 1)
        self.assertIsNone(page2["next_cursor"])

    # T17 -----------------------------------------------------------------
    def test_t17_cancel_approved_is_409(self):
        st, po, _ = call("POST", "/v1/purchase-orders", body=make_body())
        c = self.db()
        try:
            c.execute("UPDATE purchase_orders SET status='APPROVED' WHERE po_number=?",
                      (po["po_number"],))
            c.commit()
        finally:
            c.close()
        st, out, _ = call("POST", f"/v1/purchase-orders/{po['po_number']}/cancel", body={})
        self.assertEqual(st, 409)
        self.assertEqual(out["error"]["code"], "INVALID_STATE")
        self.assertFalse(out["error"]["retryable"])

    # T18 -----------------------------------------------------------------
    def test_t18_get_returns_lines(self):
        _, po, _ = call("POST", "/v1/purchase-orders", body=make_body())
        st, got, _ = call("GET", f"/v1/purchase-orders/{po['po_number']}")
        self.assertEqual(st, 200)
        self.assertEqual(got["po_number"], po["po_number"])
        self.assertEqual([l["item_code"] for l in got["lines"]], ["BOLT-M8", "NUT-M8"])

    # T19 -----------------------------------------------------------------
    def test_t19_list_filters_by_status(self):
        _, a, _ = call("POST", "/v1/purchase-orders", body=make_body(ref="ERP-2026-11-0001"))
        call("POST", "/v1/purchase-orders", body=make_body(ref="ERP-2026-11-0002"))
        call("POST", f"/v1/purchase-orders/{a['po_number']}/cancel", body={})
        st, out, _ = call("GET", "/v1/purchase-orders", {"status": "CANCELLED"})
        self.assertEqual(st, 200)
        self.assertEqual([i["po_number"] for i in out["items"]], [a["po_number"]])

    # T20 -----------------------------------------------------------------
    def test_t20_lookup_requires_both_parameters(self):
        st, out, _ = call("GET", "/v1/purchase-orders/lookup", {"buyer_id": "B01"})
        self.assertEqual(st, 400)
        self.assertEqual(out["error"]["code"], "MISSING_PARAMETER")

    # T21 -----------------------------------------------------------------
    def test_t21_bad_status_filter_is_400(self):
        st, out, _ = call("GET", "/v1/purchase-orders", {"status": "BANANA"})
        self.assertEqual(st, 400)
        self.assertEqual(out["error"]["code"], "INVALID_QUERY")

    # T22 -----------------------------------------------------------------
    def test_t22_oversized_body_is_413(self):
        st, out, _ = call("POST", "/v1/purchase-orders", raw=b"x" * (MAX_BODY + 1))
        self.assertEqual(st, 413)
        self.assertEqual(out["error"]["code"], "PAYLOAD_TOO_LARGE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
