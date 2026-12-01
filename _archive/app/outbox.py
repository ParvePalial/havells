"""Transactional outbox publisher.

The outbox row is written in the same transaction as the PO. A separate thread
then pushes the event to the ERP bridge. If the publisher crashes, restarts or
the bridge is down, the event stays PENDING and is retried; nothing is lost and
nothing is published that was not committed.

Delivery is at-least-once: the consumer de-duplicates on event_id.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

from .config import Settings
from .db import connect, write_tx
from .service import now_iso


class OutboxPublisher:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failures_left = settings.webhook_fail_times
        self.delivered = 0

    # -- delivery ---------------------------------------------------------
    def _deliver(self, row: sqlite3.Row) -> None:
        if self._failures_left > 0:
            self._failures_left -= 1
            raise ConnectionError("simulated ERP bridge outage")
        record = {
            "event_id": row["event_id"],
            "event_type": row["event_type"],
            "aggregate_id": row["aggregate_id"],
            "occurred_at": row["created_at"],
            "payload": json.loads(row["payload"]),
        }
        path = self.settings.webhook_log_path
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.delivered += 1

    # -- one pass ---------------------------------------------------------
    def publish_once(self, conn: sqlite3.Connection) -> int:
        now = time.time()
        rows = conn.execute(
            """SELECT * FROM outbox
                WHERE status = 'PENDING' AND next_attempt_at <= ?
                ORDER BY next_attempt_at LIMIT 20""",
            (now,),
        ).fetchall()
        handled = 0
        for row in rows:
            handled += 1
            try:
                self._deliver(row)
            except Exception as exc:  # noqa: BLE001 - bridge errors are opaque
                attempts = row["attempts"] + 1
                dead = attempts >= self.settings.outbox_max_attempts
                with write_tx(conn):
                    conn.execute(
                        """UPDATE outbox SET status = ?, attempts = ?, last_error = ?,
                                            next_attempt_at = ?
                            WHERE event_id = ?""",
                        (
                            "DEAD" if dead else "PENDING",
                            attempts,
                            str(exc)[:500],
                            now + min(60.0, self.settings.outbox_backoff_base * (2 ** (attempts - 1))),
                            row["event_id"],
                        ),
                    )
            else:
                with write_tx(conn):
                    conn.execute(
                        "UPDATE outbox SET status = 'SENT', attempts = attempts + 1, sent_at = ? WHERE event_id = ?",
                        (now_iso(), row["event_id"]),
                    )
        return handled

    # -- thread lifecycle -------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="outbox-publisher", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        conn = connect(self.settings.db_path, self.settings.busy_timeout_ms)
        try:
            while not self._stop.is_set():
                try:
                    self.publish_once(conn)
                except Exception:  # noqa: BLE001 - keep the publisher alive
                    pass
                self._stop.wait(self.settings.outbox_poll_seconds)
        finally:
            conn.close()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    # -- test/debug helper ------------------------------------------------
    def snapshot(self, conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM outbox GROUP BY status"
        ).fetchall()
        counts = {r["status"]: r["n"] for r in rows}
        return {
            "pending": counts.get("PENDING", 0),
            "sent": counts.get("SENT", 0),
            "dead": counts.get("DEAD", 0),
            "delivered_by_this_process": self.delivered,
        }
