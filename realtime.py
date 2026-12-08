"""
Deployment-safe realtime event transport for customer/owner order updates.

Architecture:
- HTTP-authenticated short-lived realtime ticket (2 minutes).
- WebSocket connections are authorized by the ticket.
- Redis Pub/Sub is the cross-worker/process event bus.
- Each FastAPI worker keeps only its local WebSocket connections.
- Customer connections receive only their own order events.
- Owner connections receive events for their own shop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from db import sessionLocal
from models import OnlineCustomerAuth, SessionToken, User
import jwt
from jwt import InvalidTokenError as JWTError

from security import (
    ALGORITHM,
    ROLE_CUSTOMER,
    ROLE_OWNER,
    SECRET_KEY,
    get_current_user_dict,
)

logger = logging.getLogger(__name__)


def _redis_failure_reason(error: Exception) -> str:
    """Return a safe, allowlisted Redis error category for logs."""
    if isinstance(error, redis.exceptions.AuthenticationError):
        return "authentication_failed"
    if isinstance(error, (redis.exceptions.TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    message = str(error).lower()
    if any(term in message for term in (
        "error -2 connecting",
        "error -3 connecting",
        "name or service not known",
        "temporary failure in name resolution",
        "no address associated with hostname",
        "getaddrinfo failed",
    )):
        return "dns_failure"
    if "connection refused" in message:
        return "connection_refused"
    if any(term in message for term in ("certificate verify failed", "ssl:", "tls")):
        return "tls_failure"
    if "timed out" in message or "timeout" in message:
        return "timeout"
    return "connection_error"


router = APIRouter(prefix="/api/ws", tags=["Realtime"])

REDIS_URL = os.getenv("REDIS_URL")
REALTIME_REDIS_CHANNEL = os.getenv(
    "REALTIME_REDIS_CHANNEL",
    "retail-mind:realtime:events",
)
REALTIME_TICKET_TTL_SECONDS = max(
    30,
    min(int(os.getenv("REALTIME_TICKET_TTL_SECONDS", "120")), 300),
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_realtime_ticket(
    user_id: int,
    role: str,
    shop_id: int,
    session_id: Optional[int] = None,
    auth_version: Optional[int] = None,
) -> str:
    """Create a short-lived socket ticket bound to a revocable auth session."""
    now = _utc_now()
    payload = {
        "sub": str(user_id),
        "role": role,
        "shop_id": int(shop_id),
        "type": "realtime",
        "iat": now,
        "exp": now + timedelta(seconds=REALTIME_TICKET_TTL_SECONDS),
    }
    if role == ROLE_OWNER:
        if not session_id or int(session_id) <= 0:
            raise ValueError("A tracked owner access session is required for realtime.")
        payload["session_id"] = int(session_id)
    elif role == ROLE_CUSTOMER:
        if auth_version is None or int(auth_version) <= 0:
            raise ValueError("A valid customer auth version is required for realtime.")
        payload["auth_version"] = int(auth_version)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def _decode_realtime_ticket(ticket: str) -> Dict[str, Any]:
    try:
        payload = jwt.decode(ticket, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError as exc:
        raise ValueError("Invalid or expired realtime ticket") from exc

    if payload.get("type") != "realtime":
        raise ValueError("Invalid realtime ticket type")

    if not payload.get("sub") or payload.get("role") not in {
        ROLE_OWNER,
        ROLE_CUSTOMER,
    }:
        raise ValueError("Invalid realtime ticket claims")
    try:
        if payload["role"] == ROLE_OWNER and int(payload.get("session_id") or 0) <= 0:
            raise ValueError("Tracked owner session is missing")
        if payload["role"] == ROLE_CUSTOMER and int(payload.get("auth_version") or 0) <= 0:
            raise ValueError("Customer auth version is missing")
    except (TypeError, ValueError):
        raise ValueError("Invalid realtime session claims")

    return payload


@router.get("/token")
def issue_realtime_token(
    shop_id: int = Query(0, ge=0, description="Owner shop ID; 0 means all customer shops."),
    current_user: dict = Depends(get_current_user_dict),
):
    """Issue a short-lived socket ticket after normal HTTP JWT authentication."""
    user_id = int(current_user["user_id"])
    role = current_user["role"]

    if role == ROLE_OWNER:
        # An owner may only open the realtime stream for their own shop.
        if shop_id != user_id:
            raise HTTPException(
                status_code=403,
                detail="Owners can only subscribe to their own shop realtime stream.",
            )
    elif role == ROLE_CUSTOMER:
        # Customers can use shop_id=0 to receive events for all of their shops.
        # The WebSocket layer still filters every event by customer_id.
        if shop_id < 0:
            raise HTTPException(status_code=400, detail="Invalid shop subscription.")
        if current_user.get("auth_version") is None:
            raise HTTPException(status_code=401, detail="Customer session cannot be validated.")
    else:
        raise HTTPException(status_code=403, detail="Realtime access is not enabled for this role.")

    session_id = current_user.get("session_id")
    if role == ROLE_OWNER and not session_id:
        raise HTTPException(
            status_code=401,
            detail="A tracked access session is required. Please sign in again.",
        )
    token = create_realtime_ticket(
        user_id=user_id,
        role=role,
        shop_id=shop_id,
        session_id=session_id,
        auth_version=current_user.get("auth_version"),
    )

    return {
        "token": token,
        "user_id": user_id,
        "role": role,
        "shop_id": shop_id,
        "expires_in": REALTIME_TICKET_TTL_SECONDS,
    }


@dataclass
class _RealtimeConnection:
    websocket: WebSocket
    user_id: int
    role: str
    shop_id: int
    session_id: Optional[int] = None
    auth_version: Optional[int] = None
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, payload: Dict[str, Any]) -> bool:
        try:
            async with self.send_lock:
                await self.websocket.send_json(payload)
            return True
        except Exception:
            return False


def _active_realtime_principals(connections: list[_RealtimeConnection]):
    """Batch-check local socket auth state without a database query per connection."""
    owner_session_ids = sorted({
        int(connection.session_id) for connection in connections
        if connection.role == ROLE_OWNER and connection.session_id is not None
    })
    customer_ids = sorted({
        int(connection.user_id) for connection in connections
        if connection.role == ROLE_CUSTOMER
    })
    active_owner_sessions = set()
    active_customer_versions = {}
    db = sessionLocal()
    try:
        # Keep IN lists bounded when a worker owns many concurrent sockets.
        for start in range(0, len(owner_session_ids), 5000):
            chunk = owner_session_ids[start:start + 5000]
            rows = (
                db.query(SessionToken.id)
                .join(User, User.id == SessionToken.user_id)
                .filter(
                    SessionToken.id.in_(chunk),
                    SessionToken.is_active.is_(True),
                    User.is_active.is_(True),
                )
                .all()
            )
            active_owner_sessions.update(int(row[0]) for row in rows)

        for start in range(0, len(customer_ids), 5000):
            chunk = customer_ids[start:start + 5000]
            rows = db.query(
                OnlineCustomerAuth.id,
                OnlineCustomerAuth.auth_version,
            ).filter(
                OnlineCustomerAuth.id.in_(chunk),
                OnlineCustomerAuth.is_active.is_(True),
            ).all()
            active_customer_versions.update({
                int(row[0]): int(row[1] or 1) for row in rows
            })
        return active_owner_sessions, active_customer_versions
    finally:
        db.close()


class _RealtimeManager:
    def __init__(self) -> None:
        self._connections: Dict[int, _RealtimeConnection] = {}
        self._lock = asyncio.Lock()
        self._session_monitor_task: Optional[asyncio.Task[None]] = None

    def start_session_monitor(self) -> None:
        """Start one batched revocation monitor per worker."""
        if self._session_monitor_task is None or self._session_monitor_task.done():
            self._session_monitor_task = asyncio.create_task(
                self._monitor_revoked_sessions(),
                name="retail-mind-realtime-session-monitor",
            )

    async def _monitor_revoked_sessions(self) -> None:
        while True:
            await asyncio.sleep(10)
            async with self._lock:
                connections = list(self._connections.values())
            if not connections:
                continue
            try:
                active_owner_sessions, active_customer_versions = await run_in_threadpool(
                    _active_realtime_principals, connections
                )
            except Exception:
                # Fail closed if the authorization database is unavailable.
                logger.exception("Realtime session revalidation failed; closing local sockets")
                stale = connections
            else:
                stale = []
                for connection in connections:
                    if connection.role == ROLE_OWNER:
                        is_active = connection.session_id in active_owner_sessions
                    elif connection.role == ROLE_CUSTOMER:
                        is_active = (
                            connection.auth_version is not None
                            and active_customer_versions.get(connection.user_id) == connection.auth_version
                        )
                    else:
                        is_active = False
                    if not is_active:
                        stale.append(connection)

            for connection in stale:
                try:
                    await connection.websocket.close(
                        code=1008,
                        reason="Realtime session has been revoked",
                    )
                except Exception:
                    pass
                await self.disconnect(connection.websocket)

    async def connect(self, connection: _RealtimeConnection) -> None:
        async with self._lock:
            self._connections[id(connection.websocket)] = connection

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.pop(id(websocket), None)

    @staticmethod
    def _should_deliver(connection: _RealtimeConnection, event: Dict[str, Any]) -> bool:
        try:
            event_shop_id = int(event.get("shop_id", 0))
        except (TypeError, ValueError):
            return False

        # Owner streams are scoped to exactly one shop.
        if connection.role == ROLE_OWNER:
            return event_shop_id == connection.shop_id

        # Customer streams are scoped to their own customer_id. shop_id=0 means
        # all shops for this customer, while a positive shop_id scopes to one shop.
        if connection.role == ROLE_CUSTOMER:
            try:
                event_customer_id = int(event.get("customer_id", -1))
            except (TypeError, ValueError):
                return False
            if event_customer_id != connection.user_id:
                return False
            return connection.shop_id == 0 or event_shop_id == connection.shop_id

        return False

    async def broadcast(self, event: Dict[str, Any]) -> None:
        async with self._lock:
            connections = list(self._connections.values())

        stale = []
        for connection in connections:
            if not self._should_deliver(connection, event):
                continue
            if not await connection.send(event):
                stale.append(connection.websocket)

        if stale:
            async with self._lock:
                for websocket in stale:
                    self._connections.pop(id(websocket), None)


class _RedisEventBridge:
    """One Redis subscription task per FastAPI worker/process."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task[None]] = None
        self._redis: Optional[aioredis.Redis] = None
        self._start_lock = asyncio.Lock()

    async def start(self) -> None:
        if not REDIS_URL:
            raise RuntimeError("REDIS_URL is not configured; realtime transport is disabled.")

        if self._task and not self._task.done():
            return

        async with self._start_lock:
            if self._task and not self._task.done():
                return
            self._task = asyncio.create_task(
                self._run_forever(),
                name="retail-mind-realtime-redis",
            )

            # Fail fast for the current socket if Redis is unreachable.
            try:
                if self._redis is None:
                    self._redis = aioredis.from_url(
                        REDIS_URL,
                        decode_responses=True,
                        health_check_interval=30,
                    )
                await self._redis.ping()
            except Exception:
                if self._task and not self._task.done():
                    self._task.cancel()
                self._task = None
                raise

    async def _run_forever(self) -> None:
        while True:
            pubsub = None
            try:
                if self._redis is None:
                    self._redis = aioredis.from_url(
                        REDIS_URL or "redis://localhost:6379",
                        decode_responses=True,
                        health_check_interval=30,
                    )

                pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
                await pubsub.subscribe(REALTIME_REDIS_CHANNEL)
                logger.info(
                    "Realtime Redis subscriber ready on channel %s",
                    REALTIME_REDIS_CHANNEL,
                )

                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    raw = message.get("data")
                    if not raw:
                        continue
                    try:
                        event = json.loads(raw)
                    except (TypeError, json.JSONDecodeError):
                        logger.warning("Ignoring malformed realtime event from Redis.")
                        continue
                    if isinstance(event, dict):
                        await realtime_manager.broadcast(event)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Realtime Redis subscriber disconnected "
                    "(error_type=%s, reason=%s)",
                    type(exc).__name__,
                    _redis_failure_reason(exc),
                )
                await asyncio.sleep(2)
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.close()
                    except Exception:
                        pass


realtime_manager = _RealtimeManager()
redis_event_bridge = _RedisEventBridge()

_publisher: Optional[redis.Redis] = None


def _get_sync_publisher() -> redis.Redis:
    global _publisher
    if not REDIS_URL:
        raise RuntimeError("REDIS_URL is not configured; realtime transport is disabled.")
    if _publisher is None:
        _publisher = redis.from_url(
            REDIS_URL,
            decode_responses=True,
            health_check_interval=30,
        )
    return _publisher


def publish_realtime_event(event: Dict[str, Any]) -> bool:
    """
    Publish a single JSON event after the DB transaction has committed.

    This is intentionally synchronous because the current ERP routes are
    synchronous FastAPI handlers. The Redis connection pool is reused.
    """
    if not REDIS_URL:
        logger.warning("Realtime event dropped because REDIS_URL is not configured.")
        return False

    payload = dict(event)
    payload.setdefault("version", 1)
    payload.setdefault("occurred_at", _utc_now().isoformat())

    try:
        message = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        delivered = _get_sync_publisher().publish(REALTIME_REDIS_CHANNEL, message)
        logger.debug(
            "Published realtime event type=%s event_id=%s subscribers=%s",
            payload.get("type"),
            payload.get("event_id"),
            delivered,
        )
        return True
    except Exception as exc:
        logger.error(
            "Realtime publish failed type=%s event_id=%s "
            "(error_type=%s, reason=%s)",
            payload.get("type"),
            payload.get("event_id"),
            type(exc).__name__,
            _redis_failure_reason(exc),
        )
        return False


@router.websocket("/live/{user_id}/{shop_id}")
async def realtime_socket(
    websocket: WebSocket,
    user_id: int,
    shop_id: int,
):
    """Authenticate realtime sockets using the first frame, never a URL token.

    Query-string tickets are routinely copied into reverse-proxy/access logs.
    The browser sends the short-lived ticket only after the WebSocket opens;
    no events are delivered until that frame has been validated.
    """
    await websocket.accept()

    try:
        auth_message = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
    except asyncio.TimeoutError:
        await websocket.close(code=1008, reason="Realtime authentication timed out")
        return
    except WebSocketDisconnect:
        return
    except Exception:
        await websocket.close(code=1008, reason="Realtime authentication required")
        return

    if (
        not isinstance(auth_message, dict)
        or str(auth_message.get("action", "")).strip().lower() != "authenticate"
        or not isinstance(auth_message.get("ticket"), str)
        or not auth_message["ticket"].strip()
    ):
        await websocket.close(code=1008, reason="Realtime authentication required")
        return

    try:
        payload = _decode_realtime_ticket(auth_message["ticket"])
        token_user_id = int(payload["sub"])
        token_shop_id = int(payload.get("shop_id", 0))
        role = payload["role"]

        if token_user_id != int(user_id):
            raise ValueError("Realtime ticket user mismatch")
        if token_shop_id != int(shop_id):
            raise ValueError("Realtime ticket shop mismatch")
        if role == ROLE_OWNER and shop_id != user_id:
            raise ValueError("Owner realtime scope mismatch")
        if role == ROLE_CUSTOMER and shop_id < 0:
            raise ValueError("Customer realtime scope mismatch")
    except (ValueError, TypeError, KeyError):
        await websocket.close(code=1008, reason="Invalid realtime ticket")
        return

    try:
        await redis_event_bridge.start()
    except Exception as exc:
        logger.warning(
            "Realtime connection unavailable (error_type=%s)",
            type(exc).__name__,
        )
        await websocket.close(code=1013, reason="Realtime service unavailable")
        return

    connection = _RealtimeConnection(
        websocket=websocket,
        user_id=user_id,
        role=role,
        shop_id=shop_id,
        session_id=int(payload["session_id"]) if role == ROLE_OWNER else None,
        auth_version=int(payload["auth_version"]) if role == ROLE_CUSTOMER else None,
    )
    realtime_manager.start_session_monitor()
    await realtime_manager.connect(connection)

    await connection.send(
        {
            "type": "realtime.ready",
            "version": 1,
            "role": role,
            "shop_id": shop_id,
            "occurred_at": _utc_now().isoformat(),
        }
    )

    try:
        while True:
            message = await websocket.receive_json()
            if not isinstance(message, dict):
                await connection.send(
                    {
                        "type": "realtime.error",
                        "code": "invalid_message",
                        "message": "Expected a JSON object.",
                    }
                )
                continue
            action = str(message.get("action", "")).strip().lower()

            if action == "ping":
                await connection.send(
                    {
                        "type": "realtime.pong",
                        "occurred_at": _utc_now().isoformat(),
                    }
                )
            elif action == "subscribe":
                # Subscription is implicit in the signed ticket. Keep this
                # acknowledgement for compatibility; ignore client channels.
                await connection.send(
                    {
                        "type": "realtime.subscribed",
                        "channel": "all",
                        "occurred_at": _utc_now().isoformat(),
                    }
                )
            else:
                await connection.send(
                    {
                        "type": "realtime.error",
                        "code": "unsupported_action",
                        "message": "Supported actions: ping, subscribe",
                    }
                )
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("Realtime socket ended (error_type=%s)", type(exc).__name__)
    finally:
        await realtime_manager.disconnect(websocket)
