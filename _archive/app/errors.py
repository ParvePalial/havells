"""One error envelope for every failure (nested under "error").

    {
      "error": {"code": "...", "message": "...", "retryable": false,
                "action": "...", "details": [...]},
      "request_id": "9f2c41d07a1b"
    }
"""
from __future__ import annotations

from typing import Any


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        action: str,
        *,
        retryable: bool = False,
        details: list[dict[str, Any]] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.action = action
        self.retryable = retryable
        self.details = details or []
        self.retry_after = retry_after

    def body(self, request_id: str) -> dict[str, Any]:
        err: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "action": self.action,
        }
        if self.details:
            err["details"] = self.details
        return {"error": err, "request_id": request_id}


def invalid_json(detail: str = "") -> ApiError:
    return ApiError(
        400, "INVALID_JSON",
        "Body is not valid JSON (or form data)." + (f" {detail}" if detail else ""),
        "Fix the syntax and resend. Nothing was created.",
    )


def invalid_body() -> ApiError:
    return ApiError(
        400, "INVALID_BODY",
        "The request body must be a JSON object.",
        "Send a JSON object (or form-encoded fields) and resend. Nothing was created.",
    )


def invalid_query(message: str) -> ApiError:
    return ApiError(400, "INVALID_QUERY", message, "Correct the parameter and resend.")


def missing_parameter(names: str) -> ApiError:
    return ApiError(
        400, "MISSING_PARAMETER", f"{names} are required.",
        "Add the missing parameter(s) and resend.",
    )


def validation_failed(details: list[dict[str, Any]]) -> ApiError:
    return ApiError(
        422, "VALIDATION_FAILED", "One or more fields are invalid.",
        "Fix the listed fields and resend. Retrying unchanged will fail again.",
        details=details,
    )


def key_reused() -> ApiError:
    return ApiError(
        422, "IDEMPOTENCY_KEY_REUSED",
        "This client_ref was already used with different content.",
        "If this is a NEW order use a new client_ref; if a retry, resend the original body.",
    )


def po_not_found(po_number: str) -> ApiError:
    return ApiError(
        404, "PO_NOT_FOUND", f"No PO {po_number}.",
        "Check the PO number.",
    )


def not_found_by_ref() -> ApiError:
    return ApiError(
        404, "NOT_FOUND_BY_REF",
        "No PO exists for this reference, so the earlier attempt did not commit.",
        "Safe to POST again with the same client_ref.",
    )


def route_not_found() -> ApiError:
    return ApiError(404, "ROUTE_NOT_FOUND", "Unknown path.", "Check the URL.")


def method_not_allowed(allowed: str) -> ApiError:
    return ApiError(
        405, "METHOD_NOT_ALLOWED", "HTTP method not allowed for this endpoint.",
        f"Use one of: {allowed}.",
    )


def invalid_state(status: str) -> ApiError:
    return ApiError(
        409, "INVALID_STATE", f"A {status} PO cannot be cancelled.",
        "Do not retry. Raise a change request with the supplier.",
    )


def payload_too_large(max_bytes: int) -> ApiError:
    return ApiError(
        413, "PAYLOAD_TOO_LARGE", f"Body is larger than {max_bytes} bytes.",
        "Split the order and resend.",
    )


def too_many_lines(max_lines: int) -> ApiError:
    return ApiError(
        413, "TOO_MANY_LINES", f"At most {max_lines} lines per PO.",
        "Split into several POs, each with its own client_ref.",
    )


def rate_limited(retry_after: int) -> ApiError:
    return ApiError(
        429, "RATE_LIMITED", "Too many requests.",
        "Wait Retry-After seconds, then resend with the SAME client_ref.",
        retryable=True, retry_after=retry_after,
    )


def db_busy() -> ApiError:
    return ApiError(
        503, "DB_BUSY", "System is busy; nothing was saved.",
        "Wait Retry-After seconds, resend with the SAME client_ref.",
        retryable=True, retry_after=2,
    )


def internal_error() -> ApiError:
    return ApiError(
        500, "INTERNAL_ERROR", "Unexpected server error; nothing was saved.",
        "Retry with the SAME client_ref; if it persists quote request_id.",
        retryable=True,
    )
