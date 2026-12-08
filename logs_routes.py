"""
Log ingestion endpoint for the mobile client's ComprehensiveLogger.

Previously missing entirely, which is why production logs were full of:
    POST /api/logs/ingest -> 404 Not Found

The client batches local debug/telemetry logs and POSTs them here on an
interval. This is intentionally lightweight: accept whatever shape the
client sends, store it, and always return 200/201 so the client can clear
its local buffer. It does NOT require auth - the client may be mid-401 (an
expired/expiring session) when it flushes its buffer, and we still want to
capture that log batch rather than dropping it.
"""

from datetime import datetime, timezone
import json
from typing import Any, Optional
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator, ValidationError

from db import get_db, Base
from security import check_rate_limit
from sqlalchemy import Column, Integer, String, JSON, DateTime
from sqlalchemy.orm import Session as OrmSession

router = APIRouter(prefix="/api/logs", tags=["Client Logging"])
logger = logging.getLogger(__name__)


class ClientLogBatch(BaseModel):
    session_id: Optional[str] = Field(default=None, max_length=128)
    user_id: Optional[Any] = None
    app_version: Optional[str] = Field(default=None, max_length=64)
    platform: Optional[str] = Field(default=None, max_length=32)
    logs: Optional[list[Any]] = Field(default=None, max_length=50)
    timestamp: Optional[str] = Field(default=None, max_length=64)

    @field_validator("user_id")
    def validate_user_identifier(cls, value):
        if value is None:
            return value
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ValueError("user_id must be a string or integer.")
        if len(str(value)) > 64:
            raise ValueError("user_id must be at most 64 characters.")
        return value

    @field_validator("logs")
    def validate_log_payload(cls, value):
        if value is None:
            return value
        total_bytes = 0
        for item in value:
            try:
                encoded = json.dumps(item, ensure_ascii=False, default=str).encode("utf-8")
            except (TypeError, ValueError):
                raise ValueError("Each log entry must be JSON serializable.")
            if len(encoded) > 4096:
                raise ValueError("Each log entry must be at most 4 KB.")
            total_bytes += len(encoded)
            if total_bytes > 64 * 1024:
                raise ValueError("A log batch must be at most 64 KB.")
        return value


class ClientLogEntry(Base):
    """Stores raw client log batches for later inspection/debugging."""
    __tablename__ = "client_log_batches"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String, nullable=True, index=True)
    user_id = Column(String, nullable=True, index=True)
    app_version = Column(String, nullable=True)
    platform = Column(String, nullable=True)
    payload = Column(JSON, nullable=True)
    client_timestamp = Column(String, nullable=True)
    received_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


@router.post("/ingest")
async def ingest_logs(
    request: Request,
    db: OrmSession = Depends(get_db),
    _rl: None = Depends(check_rate_limit),
):
    """
    Read at most 64 KB before Pydantic validation so even chunked requests
    cannot force the API to buffer unbounded unauthenticated telemetry.
    """
    max_body_bytes = 64 * 1024
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_body_bytes:
                raise HTTPException(status_code=413, detail="Telemetry batch exceeds the 64 KB limit.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.")

    raw_body = bytearray()
    async for chunk in request.stream():
        if len(raw_body) + len(chunk) > max_body_bytes:
            raise HTTPException(status_code=413, detail="Telemetry batch exceeds the 64 KB limit.")
        raw_body.extend(chunk)

    try:
        batch = ClientLogBatch.model_validate_json(bytes(raw_body))
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid telemetry payload.")

    try:
        entry = ClientLogEntry(
            session_id=batch.session_id,
            user_id=str(batch.user_id) if batch.user_id is not None else None,
            app_version=batch.app_version,
            platform=batch.platform,
            payload=batch.logs,
            client_timestamp=batch.timestamp,
        )
        db.add(entry)
        db.commit()
        return {"success": True, "stored": len(batch.logs or [])}
    except Exception:
        db.rollback()
        # Avoid exposing database details in a public telemetry response.
        logger.exception("Client log batch could not be persisted")
        return {"success": False, "error": "storage_unavailable"}
