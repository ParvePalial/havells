from __future__ import annotations

import datetime as dt

from app.config import Settings
from app.main import create_app

BASE = {
    "source_system": "ERP",
    "buyer_id": "BUY-204",
    "supplier_id": "SUP-1001",
    "currency": "INR",
    "requested_delivery_date": (dt.date.today() + dt.timedelta(days=10)).isoformat(),
    "notes": "Month-end replenishment",
    "lines": [
        {"sku": "BOLT-M8-30", "description": "Hex bolt M8 x 30 mm", "quantity": 500, "unit_price_cents": 450},
        {"sku": "NUT-M8", "description": "Hex nut M8", "quantity": 500, "unit_price_cents": 180},
    ],
}


def po_body(ref: str | None = "ERP-778812", **overrides):
    body = {**BASE, **overrides}
    if ref is not None:
        body["client_reference"] = ref
    body["lines"] = [dict(ln) for ln in overrides.get("lines", BASE["lines"])]
    return body


def expected_total(body) -> int:
    return sum(ln["quantity"] * ln["unit_price_cents"] for ln in body["lines"])


__all__ = ["BASE", "po_body", "expected_total", "Settings", "create_app"]
