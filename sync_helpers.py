"""Shared helpers for the offline-sync endpoints (idempotency keys, checksums)."""

import hashlib
import json
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import HTTPException

MAX_KEY_LEN = 128
MAX_SYNC_ITEMS = 500
MAX_CHUNK_ITEMS = 100
_KEY_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")


def clean_key(raw: Any) -> Optional[str]:
    """Return a validated client key, or None when absent. Rejects junk, never truncates."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > MAX_KEY_LEN - 24 or not _KEY_RE.match(text):
        raise HTTPException(status_code=400, detail="Invalid idempotency key format.")
    return text


def fingerprint(*parts: Any) -> str:
    blob = json.dumps([str(p) for p in parts], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class ItemKeyer:
    """Derives a stable per-item key for a batch.

    Priority:
      1. the item's own ``idempotency_key`` / ``client_id`` / ``local_id``
      2. ``<batch key>:<index>`` when the request carries a batch key
         (``Idempotency-Key`` header or ``batch_id`` in the payload)
      3. legacy fallback: content fingerprint + occurrence number within this
         payload, so identical lines inside one batch stay distinct and an exact
         replay of the same batch is recognised.
    """

    def __init__(self, scope: str, batch_key: Optional[str]):
        self.scope = scope
        self.batch_key = clean_key(batch_key)
        self._seen = Counter()
        self.used_legacy_fallback = False

    def key_for(self, item: dict, index: int, *fingerprint_parts: Any) -> str:
        own = clean_key(item.get("idempotency_key") or item.get("client_id") or item.get("local_id"))
        if own:
            return f"{self.scope}:{own}"
        if self.batch_key:
            return f"{self.scope}:{self.batch_key}:{index}"
        self.used_legacy_fallback = True
        fp = fingerprint(self.scope, *fingerprint_parts)
        self._seen[fp] += 1
        return f"{self.scope}:fp:{fp[:40]}:{self._seen[fp]}"


def to_decimal(raw: Any, field: str, *, allow_negative: bool = False, default: Any = 0) -> Decimal:
    value_raw = default if raw is None or raw == "" else raw
    try:
        value = Decimal(str(value_raw))
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} must be a number.")
    if not value.is_finite():
        raise HTTPException(status_code=400, detail=f"{field} must be a finite number.")
    if value < 0 and not allow_negative:
        raise HTTPException(status_code=400, detail=f"{field} must not be negative.")
    return value


def canonical_checksum(items: list) -> str:
    return hashlib.sha256(
        json.dumps(items, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
