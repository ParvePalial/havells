# The PO That Never Double-Books

### ▶ **[Click for the live demo →](https://parvepalial.github.io/havells/)**

**Try to double-book a purchase order in your browser.** The demo runs the same rules as
the Python service: fire 20 parallel requests, lose a response, or crash the server
mid-write. The database still ends up with exactly one PO.

<p>
  <a href="https://parvepalial.github.io/havells/"><img alt="Live demo" src="https://img.shields.io/badge/live%20demo-open%20in%20browser-f26b21?style=for-the-badge"></a>
  <img alt="Python 3" src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-2e9e5b?style=for-the-badge">
  <img alt="Tests" src="https://img.shields.io/badge/tests-22%2F22%20passing-2e9e5b?style=for-the-badge">
</p>

Five REST APIs that make **"click it again" completely harmless**: exactly-once
purchase-order creation on an unreliable network, even when the client can send only
plain `GET` and `POST` requests with **no custom headers**.

| | |
|---|---|
| **Author** | Parve Palial |
| **Roll Number** | 23117027 |
| **Department** | Data Science |

---

## The problem

Buyers raise POs in a web portal while an ERP job submits the same requests
automatically. At month-end, connections drop and clients retry. A naive retry handler
produces one of three failures:

| Failure | How it happens | Business consequence |
|---|---|---|
| **Double-booked** | The first POST committed, its response was lost, the client retried, and both copies were saved | The supplier ships twice and the plant pays twice |
| **Lost** | The client believes it succeeded but nothing was stored | Production waits for parts that were never ordered |
| **Half-saved** | The server crashes after the PO header is written but before its lines | A PO exists but orders nothing |

The goal: **no PO may ever be created twice, lost, or left half-saved** — including when
a request is retried or fails midway — and every failure returns a clear, actionable error.

## How it works

Think of a cloakroom: **one ticket per coat**. Hand the same ticket over ten times and
you still get the same single coat back.

1. **Ticket first.** Before sending, the client invents a `client_ref` — a random id from
   the portal, or the ERP's own document number such as `ERP-2026-11-0001`.
2. **The database is the guard.** A partial `UNIQUE (buyer_id, client_ref)` index refuses a
   second PO for the same key. There is no racy "check, then insert".
3. **All or nothing.** The PO header, every line and the PO-number counter are written in
   one `BEGIN IMMEDIATE … COMMIT` transaction. A crash rolls back everything.

> **Client rule:** on a timeout or 5xx, wait a moment and resend the **same request with
> the same ticket**. The retry is a read-only replay (`200 replayed: true`); the first
> attempt is the only one that creates (`201`).

## The five endpoints

| # | Method and path | Purpose | Success |
|---|---|---|---|
| 1 | `POST /v1/purchase-orders` | Create a PO; idempotent on `client_ref` | `201` created / `200` replayed |
| 2 | `GET /v1/purchase-orders/{po_number}` | Read one PO with its lines | `200` |
| 3 | `GET /v1/purchase-orders?buyer_id&status&limit&cursor` | List POs with keyset pagination | `200` |
| 4 | `GET /v1/purchase-orders/lookup?buyer_id&client_ref` | Recovery: "was my PO created?" | `200` / `404 NOT_FOUND_BY_REF` |
| 5 | `POST /v1/purchase-orders/{po_number}/cancel` | Cancel an `OPEN` PO; safe to repeat | `200` |

Every error uses one envelope: `code`, `message`, `retryable`, `action` and `request_id`,
so a client can branch on the code, decide with `retryable`, and show `action` to a human.

## Run it locally

Pure Python standard library — `sqlite3` + `wsgiref`, nothing to install.

```bash
python3 po_service.py          # http://127.0.0.1:8080
python3 test_po.py             # 22 checks, about 0.3 s
```

Create a PO:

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

```jsonc
// 201 Created — first attempt
{ "po_number": "PO-2026-000001", "status": "OPEN", "total_minor": 145000,
  "replayed": false, /* ...header and lines... */ }

// 200 OK — send the identical request again
{ "po_number": "PO-2026-000001", "status": "OPEN", "total_minor": 145000,
  "replayed": true }

// 422 — same ticket, different content (a business error, not a retry)
{ "error": { "code": "IDEMPOTENCY_KEY_REUSED", "retryable": false,
             "action": "New order: use a new client_ref; retry: resend the original body." } }
```

Configuration is environment-driven:

| Variable | Default | Meaning |
|---|---|---|
| `PO_DB` | `po.db` | SQLite database file |
| `PO_MAX_BODY` | `1000000` | Maximum request body in bytes |
| `PO_MAX_LINES` | `500` | Maximum lines per PO |
| `PO_DEDUPE_HOURS` | `24` | Keyless content-dedupe window |

## The twist: no custom headers

The ERP cannot send an `Idempotency-Key` header, so the key is also accepted from the
JSON/form body field `client_ref` and from the query string `?client_ref=`. All three
feed the same code path and the same unique index.

* **Case A — the ERP can add one field (expected).** Nothing is lost. Plain POST with the
  ticket in the body or URL; recovery is a plain `GET …/lookup`.
* **Case B — the ERP cannot send any key.** The server derives a SHA-256 fingerprint from
  the canonical content and deduplicates identical POs from the same buyer within 24 hours.
  This is weaker: two genuinely identical orders in the window collapse into one, and the
  response says so with `dedupe_mode: "derived_from_content"` instead of pretending to be
  exact.

## Proof, not promises

The suite runs against a real SQLite file with a fresh database per test.

```
Ran 22 tests in 0.3s
OK
```

| Experiment | Result |
|---|---|
| 40 threads POST the same `client_ref` simultaneously | **1** × `201`, **39** × `200 replayed`, **1** PO row |
| Crash injected after the header insert | **0** PO rows, **0** lines, counter unchanged |
| Retry after the crash | creates `PO-2026-000001` — gapless numbering |
| ERP-style form POST + `?client_ref=`, no custom header | safe retry, one PO |
| Cancel twice | `200` then `200 already_cancelled: true` |

## Design decisions in one line each

* **D1 — The idempotency key is business data**, stored on the PO row and enforced by the
  database's partial `UNIQUE` index. A retry replays; a reused ticket with different
  content is a `422`.
* **D2 — One transaction for everything** (key check, number allocation, header, lines)
  with `synchronous = FULL`, so `201` is only sent after the commit is durable.
* **D3 — Every operation is safe to repeat**, and a read-only lookup tells a client whose
  connection died whether the earlier POST committed.

## Project layout

```
po-system/
├── index.html          # live demo (GitHub Pages) — server logic simulated in the browser
├── po_service.py       # reference service: 5 endpoints, stdlib only
├── test_po.py          # 22 adversarial checks (concurrency, crash, headers, errors)
├── test_output.txt     # captured test run
└── _archive/           # earlier FastAPI prototype, kept for history only
```

---

<p align="center">
  <a href="https://parvepalial.github.io/havells/"><b>▶ Open the live demo</b></a>
</p>
