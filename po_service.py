"""Purchase Order service: 5 REST endpoints, exactly-once PO creation.

Pure standard library (sqlite3 + wsgiref). Run: python po_service.py
"""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import uuid
from urllib.parse import parse_qs

DB_PATH = os.environ.get("PO_DB", "po.db")
MAX_BODY, MAX_LINES, DEDUPE_HOURS = 1_000_000, 500, 24

SCHEMA = """
CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS purchase_orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  po_number TEXT NOT NULL UNIQUE,
  buyer_id TEXT NOT NULL,
  client_ref TEXT,                -- idempotency key (NULL = derived mode)
  fingerprint TEXT NOT NULL,      -- SHA-256 of canonical payload
  supplier_id TEXT NOT NULL, currency TEXT NOT NULL,
  delivery_date TEXT NOT NULL, total_minor INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN'
    CHECK(status IN ('OPEN','CANCELLED','APPROVED','CLOSED')),
  cancel_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
-- THE duplicate guard: the database itself refuses a second row for the same key.
CREATE UNIQUE INDEX IF NOT EXISTS ux_po_key
  ON purchase_orders(buyer_id, client_ref) WHERE client_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_po_fp ON purchase_orders(buyer_id, fingerprint, created_at);
CREATE TABLE IF NOT EXISTS po_lines(
  po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
  line_no INTEGER NOT NULL, item_code TEXT NOT NULL,
  quantity INTEGER NOT NULL CHECK(quantity > 0),
  unit_price_minor INTEGER NOT NULL CHECK(unit_price_minor >= 0),
  PRIMARY KEY(po_id, line_no));
"""


class ApiError(Exception):
    def __init__(s, status, code, message, action, retryable=False, details=None, retry_after=None):
        s.status, s.code, s.message, s.action = status, code, message, action
        s.retryable, s.details, s.retry_after = retryable, details, retry_after


def connect(db_path=None):
    c = sqlite3.connect(db_path or DB_PATH, timeout=5, isolation_level=None)  # manual txns
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=FULL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db(db_path=None):
    c = connect(db_path)
    c.executescript(SCHEMA)
    c.close()


class tx:  # BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on ANY exception
    def __init__(s, c): s.c = c

    def __enter__(s):
        s.c.execute("BEGIN IMMEDIATE")
        return s.c

    def __exit__(s, et, ev, tb):
        if et is None:
            s.c.execute("COMMIT")
        else:
            s.c.execute("ROLLBACK")
        return False


now = lambda: dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")


def validate_create(b, key_from_other):
    if not isinstance(b, dict):
        raise ApiError(400, "INVALID_BODY", "Body must be a JSON object.",
                       "Fix the body and resend.")
    errs = []

    def need(f, ok, why):
        if not ok:
            errs.append({"field": f, "issue": why})

    s = lambda v, n: isinstance(v, str) and 1 <= len(v.strip()) <= n
    need("buyer_id", s(b.get("buyer_id"), 32), "required string, 1-32 chars")
    need("supplier_id", s(b.get("supplier_id"), 32), "required string, 1-32 chars")
    cur = b.get("currency")
    need("currency", isinstance(cur, str) and re.fullmatch(r"[A-Z]{3}", cur or ""),
         "3-letter ISO code, e.g. INR")
    try:
        d = dt.date.fromisoformat(b.get("delivery_date", ""))
        need("delivery_date", d >= dt.date.today(), "must not be in the past")
    except (ValueError, TypeError):
        need("delivery_date", False, "required, format YYYY-MM-DD")
    lines = b.get("lines")
    if not isinstance(lines, list) or not lines:
        need("lines", False, "required non-empty list")
    elif len(lines) > MAX_LINES:
        raise ApiError(413, "TOO_MANY_LINES", f"At most {MAX_LINES} lines per PO.",
                       "Split into several POs, each with its own client_ref.")
    else:
        for i, l in enumerate(lines):
            p = f"lines[{i}]"
            if not isinstance(l, dict):
                need(p, False, "must be an object")
                continue
            need(p + ".item_code", s(l.get("item_code"), 40), "required string")
            q, u = l.get("quantity"), l.get("unit_price_minor")
            need(p + ".quantity", type(q) is int and 0 < q <= 10**7, "integer 1..10000000")
            need(p + ".unit_price_minor", type(u) is int and 0 <= u <= 10**12,
                 "integer >= 0 (paise)")
    ref = b.get("client_ref", key_from_other)
    if ref is not None:
        need("client_ref", isinstance(ref, str) and REF_RE.match(ref),
             "8-64 chars of A-Z a-z 0-9 _ . : -")
    if errs:
        raise ApiError(422, "VALIDATION_FAILED", "One or more fields are invalid.",
                       "Fix the listed fields and resend. Retrying unchanged will fail again.",
                       details=errs)
    return dict(buyer_id=b["buyer_id"].strip(), supplier_id=b["supplier_id"].strip(),
                currency=cur, delivery_date=b["delivery_date"], client_ref=ref,
                lines=[dict(item_code=l["item_code"].strip(), quantity=l["quantity"],
                            unit_price_minor=l["unit_price_minor"]) for l in lines])


def fingerprint(d):  # excludes client_ref: same business content => same fingerprint
    core = {k: d[k] for k in ("buyer_id", "supplier_id", "currency", "delivery_date", "lines")}
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def render(c, r, lines=True):
    o = {k: r[k] for k in ("po_number", "buyer_id", "client_ref", "supplier_id", "currency",
                           "delivery_date", "status", "total_minor", "created_at", "updated_at")}
    if r["cancel_reason"]:
        o["cancel_reason"] = r["cancel_reason"]
    if lines:
        o["lines"] = [dict(l) for l in c.execute(
            "SELECT line_no,item_code,quantity,unit_price_minor FROM po_lines "
            "WHERE po_id=? ORDER BY line_no", (r["id"],))]
    return o


# ---------------- 1. POST /v1/purchase-orders ----------------
def create_po(c, body, key_from_other=None, _fault=None):
    d = validate_create(body, key_from_other)
    fp = fingerprint(d)
    with tx(c):  # ONE atomic unit of work
        if d["client_ref"]:
            row = c.execute("SELECT * FROM purchase_orders WHERE buyer_id=? AND client_ref=?",
                            (d["buyer_id"], d["client_ref"])).fetchone()
            if row and row["fingerprint"] != fp:
                raise ApiError(422, "IDEMPOTENCY_KEY_REUSED",
                               "This client_ref was already used with different content.",
                               "If this is a NEW order use a new client_ref; "
                               "if a retry, resend the original body.")
            derived = False
        else:  # twist fallback: derive from content
            cutoff = (dt.datetime.now(dt.timezone.utc)
                      - dt.timedelta(hours=DEDUPE_HOURS)).isoformat()
            row = c.execute("SELECT * FROM purchase_orders WHERE buyer_id=? AND client_ref IS NULL "
                            "AND fingerprint=? AND created_at>=? ORDER BY id LIMIT 1",
                            (d["buyer_id"], fp, cutoff)).fetchone()
            derived = True
        if row:  # retry: replay, create nothing
            out = render(c, row)
            out["replayed"] = True
            if derived:
                out["dedupe_mode"] = "derived_from_content"
            return 200, out

        c.execute("INSERT INTO counters VALUES('po',0) ON CONFLICT DO NOTHING")
        c.execute("UPDATE counters SET value=value+1 WHERE name='po'")
        n = c.execute("SELECT value FROM counters WHERE name='po'").fetchone()[0]
        total = sum(l["quantity"] * l["unit_price_minor"] for l in d["lines"])
        ts = now()
        cur = c.execute("INSERT INTO purchase_orders(po_number,buyer_id,client_ref,fingerprint,"
                        "supplier_id,currency,delivery_date,total_minor,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (f"PO-{dt.date.today().year}-{n:06d}", d["buyer_id"], d["client_ref"], fp,
                         d["supplier_id"], d["currency"], d["delivery_date"], total, ts, ts))
        if _fault:
            _fault("after_header")  # test hook: simulate a crash midway
        c.executemany("INSERT INTO po_lines VALUES(?,?,?,?,?)",
                      [(cur.lastrowid, i + 1, l["item_code"], l["quantity"],
                        l["unit_price_minor"]) for i, l in enumerate(d["lines"])])
        row = c.execute("SELECT * FROM purchase_orders WHERE id=?", (cur.lastrowid,)).fetchone()
        out = render(c, row)
        out["replayed"] = False
        return 201, out


# ---------------- 2. GET /v1/purchase-orders/{po_number} ----------------
def get_po(c, po_number):
    r = c.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
    if not r:
        raise ApiError(404, "PO_NOT_FOUND", f"No PO {po_number}.", "Check the number.")
    return 200, render(c, r)


# ---------------- 3. GET /v1/purchase-orders ----------------
def list_pos(c, q):
    try:
        limit = int(q.get("limit", 20))
        after = int(q.get("cursor", 0))
    except ValueError:
        raise ApiError(400, "INVALID_QUERY", "limit/cursor must be integers.", "Fix the query.")
    if not 1 <= limit <= 100 or after < 0:
        raise ApiError(400, "INVALID_QUERY", "limit must be 1-100; cursor >= 0.", "Fix the query.")
    sql, args = "SELECT * FROM purchase_orders WHERE id>?", [after]
    st = q.get("status")
    if st:
        if st not in ("OPEN", "CANCELLED", "APPROVED", "CLOSED"):
            raise ApiError(400, "INVALID_QUERY", "Unknown status.",
                           "Use OPEN, CANCELLED, APPROVED or CLOSED.")
        sql += " AND status=?"
        args.append(st)
    if q.get("buyer_id"):
        sql += " AND buyer_id=?"
        args.append(q["buyer_id"])
    rows = c.execute(sql + " ORDER BY id LIMIT ?", args + [limit + 1]).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return 200, {"items": [render(c, r, lines=False) for r in rows],
                 "next_cursor": str(rows[-1]["id"]) if more and rows else None}


# ---------------- 4. GET /v1/purchase-orders/lookup ----------------
def lookup(c, q):
    if not q.get("buyer_id") or not q.get("client_ref"):
        raise ApiError(400, "MISSING_PARAMETER", "buyer_id and client_ref are required.",
                       "Add both and resend.")
    r = c.execute("SELECT * FROM purchase_orders WHERE buyer_id=? AND client_ref=?",
                  (q["buyer_id"], q["client_ref"])).fetchone()
    if not r:
        raise ApiError(404, "NOT_FOUND_BY_REF",
                       "No PO exists for this reference, so the earlier attempt did not commit.",
                       "Safe to POST again with the same client_ref.")
    return 200, render(c, r)


# ---------------- 5. POST /v1/purchase-orders/{po_number}/cancel ----------------
def cancel_po(c, po_number, body):
    reason = (body or {}).get("reason") if isinstance(body, dict) else None
    if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
        raise ApiError(422, "VALIDATION_FAILED", "reason must be a string up to 200 chars.",
                       "Fix and resend.", details=[{"field": "reason", "issue": "max 200 chars"}])
    with tx(c):
        r = c.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
        if not r:
            raise ApiError(404, "PO_NOT_FOUND", f"No PO {po_number}.", "Check the number.")
        if r["status"] == "CANCELLED":
            out = render(c, r)
            out["already_cancelled"] = True
            return 200, out  # idempotent
        if r["status"] != "OPEN":
            raise ApiError(409, "INVALID_STATE", f"A {r['status']} PO cannot be cancelled.",
                           "Do not retry. Raise a change request with the supplier.")
        c.execute("UPDATE purchase_orders SET status='CANCELLED',cancel_reason=?,updated_at=? "
                  "WHERE id=? AND status='OPEN'", (reason, now(), r["id"]))
        out = render(c, c.execute("SELECT * FROM purchase_orders WHERE id=?", (r["id"],)).fetchone())
        return 200, out


# ---------------- router / error mapping ----------------
ROUTES = [("POST", r"/v1/purchase-orders", "create"),
          ("GET", r"/v1/purchase-orders", "list"),
          ("GET", r"/v1/purchase-orders/lookup", "lookup"),
          ("GET", r"/v1/purchase-orders/(PO-\d{4}-\d{6})", "get"),
          ("POST", r"/v1/purchase-orders/(PO-\d{4}-\d{6})/cancel", "cancel")]


def parse_body(raw, ctype):
    if not raw.strip():
        return None
    try:
        if "x-www-form-urlencoded" in (ctype or ""):  # ERP without JSON support
            f = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            if "lines" in f:
                f["lines"] = json.loads(f["lines"])
            return f
        return json.loads(raw.decode("utf-8"))  # regardless of Content-Type
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "INVALID_JSON", "Body is not valid JSON (or form data).",
                       "Fix the syntax and resend. Nothing was created.")


def handle(method, path, query, raw=b"", ctype="", headers=None, _fault=None):
    rid, hdr = uuid.uuid4().hex[:12], {}
    try:
        if len(raw) > MAX_BODY:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Body over 1 MB.", "Split the order.")
        path = path.rstrip("/") or "/"
        allowed = set()
        hit = None
        for m, pat, name in ROUTES:
            g = re.fullmatch(pat, path)
            if g:
                allowed.add(m)
                if m == method:
                    hit = (name, g.groups())
        if not allowed:
            raise ApiError(404, "ROUTE_NOT_FOUND", "Unknown path.", "Check the URL.")
        if not hit:
            hdr["Allow"] = ", ".join(sorted(allowed))
            raise ApiError(405, "METHOD_NOT_ALLOWED", f"{method} not allowed here.",
                           f"Use: {hdr['Allow']}.")
        name, g = hit
        c = connect()
        try:
            if name == "create":
                other = query.get("client_ref") or (headers or {}).get("Idempotency-Key")
                st, out = create_po(c, parse_body(raw, ctype), other, _fault)
            elif name == "get":
                st, out = get_po(c, g[0])
            elif name == "list":
                st, out = list_pos(c, query)
            elif name == "lookup":
                st, out = lookup(c, query)
            else:
                st, out = cancel_po(c, g[0], parse_body(raw, ctype))
        finally:
            c.close()
        out["request_id"] = rid
        return st, out, hdr
    except ApiError as e:
        if e.retry_after:
            hdr["Retry-After"] = str(e.retry_after)
        err = {"code": e.code, "message": e.message, "retryable": e.retryable, "action": e.action}
        if e.details:
            err["details"] = e.details
        return e.status, {"error": err, "request_id": rid}, hdr
    except sqlite3.OperationalError:  # lock timeout etc.: nothing was committed
        hdr["Retry-After"] = "2"
        return 503, {"error": {"code": "DB_BUSY", "retryable": True,
                               "message": "System is busy; nothing was saved.",
                               "action": "Wait Retry-After seconds, resend with the SAME client_ref."},
                     "request_id": rid}, hdr
    except Exception:  # transaction already rolled back by tx()
        return 500, {"error": {"code": "INTERNAL_ERROR", "retryable": True,
                               "message": "Unexpected server error; nothing was saved.",
                               "action": "Retry with the SAME client_ref; if it persists quote request_id."},
                     "request_id": rid}, hdr


def app(environ, start_response):  # WSGI entry point
    n = int(environ.get("CONTENT_LENGTH") or 0)
    raw = environ["wsgi.input"].read(min(n, MAX_BODY + 1)) if n else b""
    q = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
    h = {"Idempotency-Key": environ.get("HTTP_IDEMPOTENCY_KEY")}
    st, out, hd = handle(environ["REQUEST_METHOD"], environ["PATH_INFO"], q, raw,
                         environ.get("CONTENT_TYPE", ""), h)
    body = json.dumps(out).encode()
    start_response(f"{st} X", [("Content-Type", "application/json"),
                               ("Content-Length", str(len(body)))] + list(hd.items()))
    return [body]


if __name__ == "__main__":
    from wsgiref.simple_server import make_server
    init_db()
    print("PO service on :8080")
    make_server("", 8080, app).serve_forever()
