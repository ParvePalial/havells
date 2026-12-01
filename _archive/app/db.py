"""Persistence layer: schema, connections and the one-transaction helper.

Key points
----------
* The idempotency record *is* the PO row: `client_ref` lives on
  `purchase_orders` and is protected by a partial UNIQUE index. There is no
  separate in-progress record that a crash could orphan.
* `BEGIN IMMEDIATE` takes the write lock before the duplicate check, so two
  concurrent retries cannot both see "not found".
* `synchronous = FULL` in WAL mode means COMMIT is on disk before we reply.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    po_number     TEXT NOT NULL UNIQUE,
    buyer_id      TEXT NOT NULL,
    client_ref    TEXT,                       -- idempotency key; NULL = derived mode
    fingerprint   TEXT NOT NULL,              -- SHA-256 of canonical business content
    supplier_id   TEXT NOT NULL,
    currency      TEXT NOT NULL,
    delivery_date TEXT NOT NULL,
    total_minor   INTEGER NOT NULL CHECK (total_minor >= 0),
    status        TEXT NOT NULL DEFAULT 'OPEN'
                  CHECK (status IN ('OPEN','CANCELLED','APPROVED','CLOSED')),
    cancel_reason TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- THE duplicate guard: the database itself refuses a second PO for the same key.
CREATE UNIQUE INDEX IF NOT EXISTS ux_po_key
    ON purchase_orders (buyer_id, client_ref)
    WHERE client_ref IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_po_fp  ON purchase_orders (buyer_id, fingerprint, created_at);
CREATE INDEX IF NOT EXISTS ix_po_list ON purchase_orders (id);

CREATE TABLE IF NOT EXISTS po_lines (
    po_id            INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
    line_no          INTEGER NOT NULL,
    item_code        TEXT NOT NULL,
    quantity         INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor >= 0),
    PRIMARY KEY (po_id, line_no)
);
"""


def connect(db_path: str, busy_timeout_ms: int = 10_000) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path,
        timeout=busy_timeout_ms / 1000.0,
        isolation_level=None,              # explicit BEGIN / COMMIT
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def init_db(db_path: str, busy_timeout_ms: int = 10_000) -> None:
    conn = connect(db_path, busy_timeout_ms)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO counters (name, value) VALUES ('po', 0)")
    finally:
        conn.close()


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE … COMMIT, or ROLLBACK on *any* exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
