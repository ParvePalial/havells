"""Runtime configuration, read once at application start-up."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


@dataclass(frozen=True)
class Settings:
    db_path: str = "data/po.db"
    # A request body larger than this is rejected before it is parsed.
    max_body_bytes: int = 1_000_000
    max_lines: int = 500
    # How long a keyless ("derived from content") duplicate is recognised.
    dedupe_hours: int = 24
    busy_timeout_ms: int = 10_000
    # Test-only fault injection: crash after the header insert, inside the tx.
    enable_fault_injection: bool = False
    fault_stage: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.getenv("PO_DB_PATH", "data/po.db"),
            max_body_bytes=_int("PO_MAX_BODY_BYTES", 1_000_000),
            max_lines=_int("PO_MAX_LINES", 500),
            dedupe_hours=_int("PO_DEDUPE_HOURS", 24),
            busy_timeout_ms=_int("PO_BUSY_TIMEOUT_MS", 10_000),
            enable_fault_injection=os.getenv("PO_ENABLE_FAULT_INJECTION", "0") == "1",
            fault_stage=os.getenv("PO_FAULT_STAGE", ""),
        )

    def ensure_dirs(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
