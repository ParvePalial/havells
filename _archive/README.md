# Plant Purchase Order API

A retry-safe purchase-order service: **no PO is ever created twice, lost, or left half-saved**, even when clients time out and retry, or when the process dies mid-request.

- Language: Python 3.13 · FastAPI · Pydantic v2
- Storage: SQLite (WAL, `synchronous=FULL`), one transaction per request
- Tests: 37 end-to-end tests, including 200-way parallel retry storms and fault injection
- No custom headers required: the idempotency key travels in the JSON body

## Quick start

```bash
cd po-system
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8080
# interactive docs: http://127.0.0.1:8080/docs
```

```bash
curl -s -X POST http://127.0.0.1:8080/api/v1/purchase-orders \
  -H 'Content-Type: application/json' \
  -d '{
    "client_reference": "ERP-778812",
    "source_system": "ERP",
    "buyer_id": "BUY-204",
    "supplier_id": "SUP-1001",
    "currency": "INR",
    "requested_delivery_date": "2026-12-15",
    "lines": [
      {"sku": "BOLT-M8-30", "description": "Hex bolt M8 x 30 mm", "quantity": 500, "unit_price_cents": 450},
      {"sku": "NUT-M8", "description": "Hex nut M8", "quantity": 500, "unit_price_cents": 180}
    ]
  }'
```

Send the exact same request again: same `po_number`, `"idempotent_replay": true`, no second row.

## The five endpoints

| # | Method | Path | Purpose |
|---|--------|------|---------|
| 1 | POST | `/api/v1/purchase-orders` | Create a PO (idempotent) |
| 2 | GET | `/api/v1/purchase-orders/{po_number}` | Read one PO with lines/history |
| 3 | GET | `/api/v1/purchase-orders` | List/filter, and exact lookup by `client_reference` |
| 4 | POST | `/api/v1/purchase-orders/{po_number}/submit` | DRAFT → SUBMITTED (idempotent) |
| 5 | POST | `/api/v1/purchase-orders/{po_number}/cancel` | Cancel (idempotent, terminal) |

`GET /healthz` and `/openapi.json` are operational endpoints, not part of the five business APIs.

## Design in one paragraph

The caller's stable document id (`client_reference`, e.g. the ERP document number) is the idempotency key. It is stored in the body, so clients that cannot send headers still get full protection. A request hash distinguishes "retry" from "key reused with different data". The PO header, lines, audit row, outbox event and idempotency record are written in **one** SQLite transaction using `BEGIN IMMEDIATE`; the primary key on `(scope, idem_key)` and a unique index on `(source_system, client_reference)` make a second insert impossible. Concurrent duplicates wait on the writer lock and then replay the committed result. Events are published through a transactional outbox, so an acknowledged PO always reaches the ERP at least once and nothing uncommitted ever leaks out.

Clients without any key fall back to a 24-hour content fingerprint and the PO is flagged `review_required`.

## Error envelope

Every failure – 4xx and 5xx – uses the same JSON shape (RFC 9457 style) with `code`, `status`, `title`, `detail`, `retryable`, `next_action`, `trace_id` and optional field-level `errors`.

| Status | Code | Retryable | Client action |
|--------|------|-----------|---------------|
| 400 | `MALFORMED_JSON` | no | Fix JSON |
| 400 | `INVALID_CURSOR` | no | Restart pagination |
| 404 | `PO_NOT_FOUND` | no | Check number / look up by reference |
| 404 | `SUPPLIER_NOT_FOUND` | no | Use an approved supplier |
| 409 | `IDEMPOTENCY_KEY_REUSED` | no | New key, or resend original payload |
| 409 | `VERSION_CONFLICT` | no | Re-read, re-apply, resend |
| 409 | `INVALID_STATE_TRANSITION` | no | Read status; raise a new PO |
| 413 | `PAYLOAD_TOO_LARGE` | no | Split the order |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | no | Send `application/json` |
| 422 | `VALIDATION_ERROR` | no | Fix listed fields |
| 422 | `AMOUNT_MISMATCH` | no | Drop client total / fix lines |
| 422 | `CLIENT_REFERENCE_MISMATCH` | no | Make header and body key identical |
| 429 | `RATE_LIMITED` | yes | Honour `Retry-After` |
| 500 | `INTERNAL_ERROR` | yes | Retry same key |
| 503 | `DATABASE_BUSY` | yes | Retry with backoff |

## Project layout

```
po-system/
├── app/
│   ├── config.py        runtime settings
│   ├── db.py            schema, connections, transaction helper
│   ├── errors.py        error catalogue / envelope
│   ├── schemas.py       request contracts + canonical hashing
│   ├── service.py       create / read / list / transition logic
│   ├── outbox.py        at-least-once event publisher
│   └── main.py          HTTP layer, middleware, handlers
├── tests/               37 end-to-end tests
├── demo/run_demo.py     benchmark + failure demonstration
└── requirements.txt
```

## Tests and demo

```bash
python3 -m pytest            # 37 passed
python3 demo/run_demo.py     # writes demo/results.json
```

The demo produces the numbers quoted in the submission: 200 concurrent retries of one order create exactly 1 PO; 200 concurrent distinct orders create exactly 200; a crash between line inserts leaves 0 rows and the retry creates exactly 1.
