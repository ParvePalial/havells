# Purchase Order Service — exactly-once PO creation

A small, dependency-free reference implementation of the design in
`../submission/Student_Submission.pdf`.

* Python standard library only (`sqlite3` + `wsgiref`)
* Five REST endpoints, GET and POST only
* `client_ref` idempotency key, enforced by a partial UNIQUE index
* Header, lines and PO-number counter in one `BEGIN IMMEDIATE` transaction
* Idempotent cancel and a read-only recovery lookup

## Run

```bash
cd po-system
python3 po_service.py          # http://127.0.0.1:8080
```

Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `PO_DB` | `po.db` | SQLite database file |
| `PO_MAX_BODY` | `1000000` | Maximum request body in bytes |
| `PO_MAX_LINES` | `500` | Maximum lines per PO |
| `PO_DEDUPE_HOURS` | `24` | Keyless content-dedupe window |

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/purchase-orders` | Create a PO; `201` first time, `200 replayed:true` on retry |
| `GET` | `/v1/purchase-orders/{po_number}` | Read one PO with its lines |
| `GET` | `/v1/purchase-orders?buyer_id&status&limit&cursor` | List POs with keyset pagination |
| `GET` | `/v1/purchase-orders/lookup?buyer_id&client_ref` | Was my PO created? `200` / `404 NOT_FOUND_BY_REF` |
| `POST` | `/v1/purchase-orders/{po_number}/cancel` | Cancel an OPEN PO; cancelling twice is a no-op |

### Create

```bash
curl -X POST http://127.0.0.1:8080/v1/purchase-orders \
  -H 'Content-Type: application/json' \
  -d '{
    "client_ref": "ERP-2026-11-0001",
    "buyer_id": "B01",
    "supplier_id": "S9",
    "currency": "INR",
    "delivery_date": "2026-12-31",
    "lines": [
      {"item_code": "BOLT-M8", "quantity": 100, "unit_price_minor": 1250},
      {"item_code": "NUT-M8",  "quantity": 50,  "unit_price_minor": 400}
    ]
  }'
```

The same POST sent again with the same `client_ref` returns `200` with the
original PO and `"replayed": true`. A different body with the same key returns
`422 IDEMPOTENCY_KEY_REUSED`.

## Test

```bash
python3 test_po.py             # 22 checks
```

## Archive

`_archive/` contains an earlier FastAPI prototype from the exploratory phase.
It is not used by the reference implementation and is kept only for history.
