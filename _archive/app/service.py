"""Business logic: create, read, list, lookup and cancel POs."""
from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any

from . import errors
from .config import Settings
from .db import tx
from .schemas import CancelIn, CreateIn, fingerprint, total_minor, valid_ref


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _lines(conn: sqlite3.Connection, po_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT line_no, item_code, quantity, unit_price_minor "
        "FROM po_lines WHERE po_id = ? ORDER BY line_no",
        (po_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def render(conn: sqlite3.Connection, row: sqlite3.Row, *, lines: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "po_number": row["po_number"],
        "buyer_id": row["buyer_id"],
        "client_ref": row["client_ref"],
        "supplier_id": row["supplier_id"],
        "currency": row["currency"],
        "delivery_date": row["delivery_date"],
        "status": row["status"],
        "total_minor": row["total_minor"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if row["cancel_reason"]:
        out["cancel_reason"] = row["cancel_reason"]
    if lines:
        out["lines"] = _lines(conn, row["id"])
    return out


def _row_by_number(conn: sqlite3.Connection, po_number: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM purchase_orders WHERE po_number = ?", (po_number,)
    ).fetchone()


def create(
    conn: sqlite3.Connection,
    data: CreateIn,
    *,
    external_key: str | None,
    settings: Settings,
) -> tuple[dict[str, Any], int]:
    """Create a PO exactly once. Returns (body, http_status)."""
    ref = data.client_ref or external_key
    if not valid_ref(ref):
        raise errors.validation_failed(
            [{"field": "client_ref", "issue": "8-64 chars of A-Z a-z 0-9 _ . : -"}]
        )

    fp = fingerprint(data)
    total = total_minor(data)

    with tx(conn):
        if ref is not None:
            row = conn.execute(
                "SELECT * FROM purchase_orders WHERE buyer_id = ? AND client_ref = ?",
                (data.buyer_id, ref),
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != fp:
                    raise errors.key_reused()
                out = render(conn, row)
                out["replayed"] = True
                return out, 200
        else:
            # Twist fallback: identical business content from the same buyer
            # inside the window is treated as a retry.
            cutoff = (
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=settings.dedupe_hours)
            ).isoformat(timespec="seconds")
            row = conn.execute(
                "SELECT * FROM purchase_orders "
                "WHERE buyer_id = ? AND client_ref IS NULL AND fingerprint = ? "
                "AND created_at >= ? ORDER BY id LIMIT 1",
                (data.buyer_id, fp, cutoff),
            ).fetchone()
            if row is not None:
                out = render(conn, row)
                out["replayed"] = True
                out["dedupe_mode"] = "derived_from_content"
                return out, 200

        conn.execute("INSERT INTO counters (name, value) VALUES ('po', 0) ON CONFLICT DO NOTHING")
        conn.execute("UPDATE counters SET value = value + 1 WHERE name = 'po'")
        seq = conn.execute("SELECT value FROM counters WHERE name = 'po'").fetchone()["value"]
        po_number = f"PO-{dt.date.today().year}-{seq:06d}"
        ts = now_iso()

        cur = conn.execute(
            "INSERT INTO purchase_orders "
            "(po_number, buyer_id, client_ref, fingerprint, supplier_id, currency, "
            " delivery_date, total_minor, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)",
            (
                po_number,
                data.buyer_id,
                ref,
                fp,
                data.supplier_id,
                data.currency,
                data.delivery_date.isoformat(),
                total,
                ts,
                ts,
            ),
        )
        po_id = cur.lastrowid

        if settings.enable_fault_injection and settings.fault_stage == "after_header":
            raise RuntimeError("injected fault after PO header")

        conn.executemany(
            "INSERT INTO po_lines (po_id, line_no, item_code, quantity, unit_price_minor) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (po_id, i, ln.item_code, ln.quantity, ln.unit_price_minor)
                for i, ln in enumerate(data.lines, start=1)
            ],
        )

        row = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (po_id,)).fetchone()
        out = render(conn, row)
        out["replayed"] = False
        return out, 201


def get(conn: sqlite3.Connection, po_number: str) -> dict[str, Any]:
    row = _row_by_number(conn, po_number)
    if row is None:
        raise errors.po_not_found(po_number)
    return render(conn, row)


def lookup(conn: sqlite3.Connection, buyer_id: str, client_ref: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM purchase_orders WHERE buyer_id = ? AND client_ref = ?",
        (buyer_id, client_ref),
    ).fetchone()
    if row is None:
        raise errors.not_found_by_ref()
    return render(conn, row)


def list_pos(
    conn: sqlite3.Connection,
    *,
    buyer_id: str | None,
    status: str | None,
    limit: int,
    cursor: int,
) -> dict[str, Any]:
    sql = "SELECT * FROM purchase_orders WHERE id > ?"
    args: list[Any] = [cursor]
    if status:
        sql += " AND status = ?"
        args.append(status)
    if buyer_id:
        sql += " AND buyer_id = ?"
        args.append(buyer_id)
    rows = conn.execute(sql + " ORDER BY id LIMIT ?", args + [limit + 1]).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [render(conn, r, lines=False) for r in rows],
        "next_cursor": str(rows[-1]["id"]) if more and rows else None,
    }


def cancel(conn: sqlite3.Connection, po_number: str, body: CancelIn) -> tuple[dict[str, Any], int]:
    with tx(conn):
        row = _row_by_number(conn, po_number)
        if row is None:
            raise errors.po_not_found(po_number)

        if row["status"] == "CANCELLED":
            out = render(conn, row)
            out["already_cancelled"] = True
            return out, 200

        if row["status"] != "OPEN":
            raise errors.invalid_state(row["status"])

        conn.execute(
            "UPDATE purchase_orders SET status = 'CANCELLED', cancel_reason = ?, updated_at = ? "
            "WHERE id = ? AND status = 'OPEN'",
            (body.reason, now_iso(), row["id"]),
        )
        updated = _row_by_number(conn, po_number)
        return render(conn, updated), 200
