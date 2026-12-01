"""Wire contracts and canonical hashing."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")
MAX_LINES = 500
MAX_QTY = 10_000_000
MAX_UNIT_PRICE = 10**12


class LineIn(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    item_code: str = Field(min_length=1, max_length=40)
    quantity: int = Field(ge=1, le=MAX_QTY)
    unit_price_minor: int = Field(ge=0, le=MAX_UNIT_PRICE)


class CreateIn(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    buyer_id: str = Field(min_length=1, max_length=32)
    supplier_id: str = Field(min_length=1, max_length=32)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    delivery_date: dt.date
    client_ref: str | None = Field(default=None, pattern=REF_RE.pattern)
    lines: list[LineIn] = Field(min_length=1, max_length=MAX_LINES)

    @field_validator("delivery_date")
    @classmethod
    def not_in_past(cls, v: dt.date) -> dt.date:
        if v < dt.date.today():
            raise ValueError("must not be in the past")
        return v


class CancelIn(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    reason: str | None = Field(default=None, max_length=200)


def valid_ref(value: str | None) -> bool:
    return value is None or bool(REF_RE.match(value))


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def fingerprint(data: CreateIn) -> str:
    """Stable identity of the *business* content (client_ref excluded)."""
    core = {
        "buyer_id": data.buyer_id,
        "supplier_id": data.supplier_id,
        "currency": data.currency,
        "delivery_date": data.delivery_date.isoformat(),
        "lines": sorted(
            (
                {
                    "item_code": ln.item_code,
                    "quantity": ln.quantity,
                    "unit_price_minor": ln.unit_price_minor,
                }
                for ln in data.lines
            ),
            key=lambda ln: ln["item_code"],
        ),
    }
    return hashlib.sha256(canonical(core).encode("utf-8")).hexdigest()


def total_minor(data: CreateIn) -> int:
    return sum(ln.quantity * ln.unit_price_minor for ln in data.lines)
