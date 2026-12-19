"""Structured, correctly classified errors for the Ask Query pipeline.

Every failure mode gets its own HTTP status and machine-readable ``code`` so
clients never have to guess. ``detail`` stays a plain string, exactly as before,
so existing clients (and tests) that only read ``detail`` keep working; the new
fields are additive.

Status map:
    actual rate limit (provider or app)      429  (+ Retry-After)
    SQL validation / unanswerable question   422
    SQL could not execute (bad SQL)          422
    database unavailable / internal DB error 500 (503 for connection loss)
    AI provider failure                      502
    AI provider / request timeout            504
"""
from __future__ import annotations

from fastapi import HTTPException

# Error codes (stable contract for the dashboard).
SQL_VALIDATION_REJECTED = "SQL_VALIDATION_REJECTED"
SQL_NOT_GENERATED = "SQL_NOT_GENERATED"
SQL_EXECUTION_REJECTED = "SQL_EXECUTION_REJECTED"
SQL_REVIEW_UNAVAILABLE = "SQL_REVIEW_UNAVAILABLE"
DATABASE_ERROR = "DATABASE_ERROR"
DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
AI_PROVIDER_RATE_LIMITED = "AI_PROVIDER_RATE_LIMITED"
AI_PROVIDER_TIMEOUT = "AI_PROVIDER_TIMEOUT"
AI_PROVIDER_ERROR = "AI_PROVIDER_ERROR"

# Codes whose HTTP 429 is a *genuine* rate limit. The dashboard may show
# "Rate Limited" only for these (plus AI_BURST_LIMIT / AI_QUERY_LIMIT_REACHED
# emitted by the quota middleware).
RATE_LIMIT_CODES = frozenset({
    AI_PROVIDER_RATE_LIMITED, "AI_BURST_LIMIT", "AI_QUERY_LIMIT_REACHED",
})


class AskQueryError(HTTPException):
    """HTTPException that also carries a machine-readable code and retry hints."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after: int | None = None,
        reason: str | None = None,
    ) -> None:
        headers = {"Retry-After": str(int(retry_after))} if retry_after else None
        super().__init__(status_code=status_code, detail=message, headers=headers)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after
        self.reason = reason

    def to_body(self) -> dict:
        body = {
            "detail": self.detail,
            "code": self.code,
            "retryable": self.retryable,
        }
        if self.retry_after:
            body["retry_after_seconds"] = int(self.retry_after)
        if self.reason:
            body["reason"] = self.reason
        return body


def classify_db_error(exc: BaseException) -> tuple[int, str, str, bool]:
    """Map a SQLAlchemy/driver exception to (status, code, message, retryable).

    Connection-level failures are ours (500/503). A query the database rejects
    because the generated SQL referenced a bad table/column is the *question's*
    problem (422), not a server fault.
    """
    from sqlalchemy.exc import (
        DBAPIError, InterfaceError, OperationalError, ProgrammingError, DataError,
    )

    if isinstance(exc, (OperationalError, InterfaceError)) or (
        isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False)
    ):
        return (
            503, DATABASE_UNAVAILABLE,
            "The shop database is temporarily unavailable. Please try again shortly.",
            True,
        )
    if isinstance(exc, (ProgrammingError, DataError)):
        return (
            422, SQL_EXECUTION_REJECTED,
            "I couldn't turn that question into a query the shop database accepts. "
            "Try rephrasing it with the metric and period you want.",
            False,
        )
    return (
        500, DATABASE_ERROR,
        "The shop database returned an unexpected error. Please try again.",
        True,
    )


def is_timeout_error(exc: BaseException) -> bool:
    """Recognise provider/client timeouts across SDK versions."""
    import asyncio
    import socket

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, socket.timeout)):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "timedout" in name
