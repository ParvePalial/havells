"""FastAPI application factory: HTTP layer, middleware, error handling.

Run with:  uvicorn app.main:app --host 127.0.0.1 --port 8080
"""
from __future__ import annotations

import datetime as dt
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Iterator

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import errors, service
from .config import Settings
from .db import connect, init_db
from .outbox import OutboxPublisher
from .schemas import PurchaseOrderIn, TransitionIn

logger = logging.getLogger("po.api")

TRACE_HEADER = "X-Trace-Id"


# --------------------------------------------------------------------------
# Rate limiting: token bucket per client identity, POSTs only (writes are the
# scarce resource; GETs are cheap reads against the WAL).
# --------------------------------------------------------------------------
class TokenBuckets:
    def __init__(self, rate_per_second: float, burst: int) -> None:
        self.rate = rate_per_second
        self.burst = burst
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, updated_at)
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        if self.rate <= 0:
            return True, 0
        now = time.monotonic()
        with self._lock:
            tokens, updated = self._buckets.get(key, (float(self.burst), now))
            tokens = min(self.burst, tokens + (now - updated) * self.rate)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                return True, 0
            wait = max(1, int((1.0 - tokens) / self.rate) + 1)
            self._buckets[key] = (tokens, now)
            return False, wait


def _trace(request: Request) -> str:
    return getattr(request.state, "trace_id", str(uuid.uuid4()))


def _error_response(request: Request, err: errors.ApiError) -> JSONResponse:
    trace = _trace(request)
    headers = {TRACE_HEADER: trace, **err.headers}
    return JSONResponse(err.body(trace, request.url.path), status_code=err.status, headers=headers)


def _validation_items(exc: RequestValidationError) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for e in exc.errors():
        loc = [str(p) for p in e.get("loc", ()) if p != "body"]
        field = ""
        for part in loc:
            if part.isdigit():
                field += f"[{part}]"
            else:
                field = f"{field}.{part}" if field else part
        items.append(
            {
                "field": field or "body",
                "issue": e.get("msg", "invalid value"),
                "type": e.get("type", "value_error"),
            }
        )
    return items


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_dirs()
    init_db(settings.db_path, settings.busy_timeout_ms)

    publisher = OutboxPublisher(settings)
    buckets = TokenBuckets(settings.rate_limit_per_second, settings.rate_limit_burst)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        publisher.start()
        try:
            yield
        finally:
            publisher.stop()

    app = FastAPI(
        title="Plant Purchase Order API",
        version="1.0.0",
        description=(
            "Retry-safe purchase orders. Every POST is idempotent; every write is a single "
            "transaction; every error is machine-readable."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.publisher = publisher

    # ---------------------------------------------------------------- middleware
    @app.middleware("http")
    async def guard(request: Request, call_next):
        request.state.trace_id = str(uuid.uuid4())
        if request.method == "POST":
            ctype = request.headers.get("content-type", "")
            if "application/json" not in ctype:
                return _error_response(request, errors.unsupported_media_type(ctype))

            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > settings.max_body_bytes:
                return _error_response(request, errors.payload_too_large(settings.max_body_bytes))

            client = request.client.host if request.client else "unknown"
            allowed, retry_after = buckets.allow(client)
            if not allowed:
                return _error_response(request, errors.rate_limited(retry_after))

            body = await request.body()          # cached for the route below
            if len(body) > settings.max_body_bytes:
                return _error_response(request, errors.payload_too_large(settings.max_body_bytes))

        response = await call_next(request)
        response.headers[TRACE_HEADER] = request.state.trace_id
        return response

    # ---------------------------------------------------------------- handlers
    @app.exception_handler(errors.ApiError)
    async def handle_api_error(request: Request, exc: errors.ApiError):
        return _error_response(request, exc)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, exc: RequestValidationError):
        raw = exc.errors()
        if any(e.get("type") == "json_invalid" for e in raw):
            detail = next((e.get("msg", "") for e in raw if e.get("type") == "json_invalid"), "")
            return _error_response(request, errors.malformed_json(detail))
        return _error_response(request, errors.validation_error(_validation_items(exc)))

    @app.exception_handler(sqlite3.OperationalError)
    async def handle_sqlite(request: Request, exc: sqlite3.OperationalError):
        logger.warning("sqlite error trace=%s: %s", _trace(request), exc)
        if "locked" in str(exc) or "busy" in str(exc):
            return _error_response(request, errors.database_busy())
        return _error_response(request, errors.internal_error())

    @app.exception_handler(StarletteHTTPException)
    async def handle_http(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return _error_response(request, errors.not_found_route(request.url.path))
        if exc.status_code == 405:
            return _error_response(request, errors.method_not_allowed(request.method, request.url.path))
        err = errors.ApiError(
            exc.status_code,
            f"HTTP_{exc.status_code}",
            "Request rejected",
            str(exc.detail),
            "Check the request against GET /openapi.json.",
        )
        return _error_response(request, err)

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception):
        logger.exception("unhandled error trace=%s", _trace(request))
        return _error_response(request, errors.internal_error())

    # ---------------------------------------------------------------- db session
    def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
        conn = connect(request.app.state.settings.db_path, request.app.state.settings.busy_timeout_ms)
        try:
            yield conn
        finally:
            conn.close()

    # ---------------------------------------------------------------- routes
    tags = ["purchase-orders"]

    @app.post("/api/v1/purchase-orders", status_code=201, tags=tags, summary="Create a purchase order")
    def create_po(request: Request, payload: PurchaseOrderIn, conn: sqlite3.Connection = Depends(get_conn)):
        body, status, replayed = service.create_po(
            conn,
            payload,
            settings=request.app.state.settings,
            header_key=request.headers.get("idempotency-key"),
            query_key=request.query_params.get("client_reference"),
            trace_id=_trace(request),
        )
        headers = {
            "Location": f"/api/v1/purchase-orders/{body['po_number']}",
            "X-Idempotent-Replay": "true" if replayed else "false",
            "X-Dedupe-Mode": body["dedupe"]["mode"],
            "X-Review-Required": "true" if body["dedupe"]["review_required"] else "false",
        }
        return JSONResponse(body, status_code=status, headers=headers)

    @app.get("/api/v1/purchase-orders", tags=tags, summary="List / look up purchase orders")
    def list_purchase_orders(
        request: Request,
        conn: sqlite3.Connection = Depends(get_conn),
        client_reference: str | None = Query(
            None, max_length=64,
            description="Exact business key lookup. A plain GET, so header-less ERP clients can pre-check.",
        ),
        source_system: str | None = Query(None, pattern="^(PORTAL|ERP)$"),
        status: str | None = Query(None, pattern="^(DRAFT|SUBMITTED|CANCELLED)$"),
        buyer_id: str | None = Query(None, max_length=32),
        supplier_id: str | None = Query(None, max_length=32),
        date_from: dt.date | None = Query(None),
        date_to: dt.date | None = Query(None),
        limit: int = Query(20, ge=1, le=100),
        cursor: str | None = Query(None, max_length=512),
    ):
        return service.list_pos(
            conn,
            client_reference=client_reference,
            source_system=source_system,
            status=status,
            buyer_id=buyer_id,
            supplier_id=supplier_id,
            date_from=date_from.isoformat() if date_from else None,
            date_to=date_to.isoformat() if date_to else None,
            limit=limit,
            cursor=cursor,
        )

    @app.get("/api/v1/purchase-orders/{po_number}", tags=tags, summary="Read one purchase order")
    def get_purchase_order(po_number: str, conn: sqlite3.Connection = Depends(get_conn), include_history: bool = Query(False)):
        return service.get_po(conn, po_number, include_history)

    @app.post(
        "/api/v1/purchase-orders/{po_number}/submit",
        tags=tags,
        summary="Submit a draft purchase order (idempotent)",
    )
    def submit_po(po_number: str, payload: TransitionIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        body, status, replayed = service.transition(
            conn, po_number, "submit", payload, trace_id=_trace(request)
        )
        return JSONResponse(body, status_code=status, headers={"X-Idempotent-Replay": str(replayed).lower()})

    @app.post(
        "/api/v1/purchase-orders/{po_number}/cancel",
        tags=tags,
        summary="Cancel a purchase order (idempotent, compensating action)",
    )
    def cancel_po(po_number: str, payload: TransitionIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        body, status, replayed = service.transition(
            conn, po_number, "cancel", payload, trace_id=_trace(request)
        )
        return JSONResponse(body, status_code=status, headers={"X-Idempotent-Replay": str(replayed).lower()})

    # Operational endpoint only - not part of the five business APIs.
    @app.get("/healthz", tags=["ops"], summary="Liveness / outbox health")
    def healthz(conn: sqlite3.Connection = Depends(get_conn)):
        conn.execute("SELECT 1").fetchone()
        return {
            "status": "ok",
            "outbox": publisher.snapshot(conn),
            "rate_limit_per_second": settings.rate_limit_per_second,
        }

    return app


app = create_app()
