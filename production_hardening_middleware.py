"""Production-only request hardening for the online storefront.

This module is loaded by the Render entrypoint after the FastAPI app is created.
It deliberately wraps existing endpoints instead of duplicating business logic.
"""

import hashlib
import hmac
import json
import re
from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from db import sessionLocal
from models import OnlineOrder
from security import SECRET_KEY, decode_token, _require_active_access_session

_GUEST_ORDER_PATH = "/store/guest-order"
_GUEST_TRACK_RE = re.compile(r"^/store/order/(\d+)/guest-track$")
_OWNER_ACTION_RE = re.compile(r"^/store/owner/orders/(\d+)/action$")


def _tracking_token(order_id: int, phone: str) -> str:
    message = f"guest-order:{order_id}:{phone.strip()}".encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _authorized_owner_id(request: Request) -> Optional[int]:
    """Return the authenticated owner ID, or None for non-owner/invalid credentials."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    try:
        payload = decode_token(header.split(" ", 1)[1].strip())
        subject = int(payload.get("sub"))
        role = str(payload.get("role", "")).strip().upper()
        if payload.get("type") not in (None, "access") or role != "OWNER" or subject <= 0:
            return None
        # Validate tracked sessions before the middleware reads order state.
        if payload.get("jti"):
            db = sessionLocal()
            try:
                _require_active_access_session(
                    db, header.split(" ", 1)[1].strip(), payload, subject, role
                )
            finally:
                db.close()
        return subject
    except Exception:
        return None


def _json_response_like(response: Response, payload: dict) -> JSONResponse:
    headers = dict(response.headers)
    headers.pop("content-length", None)
    headers.pop("content-encoding", None)
    return JSONResponse(status_code=response.status_code, content=payload, headers=headers)


def install(app) -> None:
    """Install production request guards on the already-created FastAPI app."""
    if getattr(app.state, "production_hardening_installed", False):
        return
    app.state.production_hardening_installed = True

    @app.middleware("http")
    async def production_hardening(request: Request, call_next):
        path = request.url.path

        guest_order = path == _GUEST_ORDER_PATH and request.method == "POST"
        guest_payload: Optional[dict] = None
        if guest_order:
            try:
                raw = await request.body()
                guest_payload = json.loads(raw or b"{}")
            except Exception:
                return JSONResponse(status_code=400, content={"detail": "Invalid JSON request body."})

            requested_payment = str(guest_payload.get("payment_method", "COD")).upper()
            if requested_payment != "COD":
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Online payments are not enabled yet. Please use Cash on Delivery."},
                )

            # Fail closed when Firebase verification is supplied but does not
            # match the phone number entered at checkout.
            firebase_token = guest_payload.get("firebase_id_token")
            phone = str(guest_payload.get("phone", "")).strip()
            if firebase_token:
                try:
                    import firebase_admin
                    from firebase_admin import auth

                    if not firebase_admin._apps:
                        return JSONResponse(status_code=503, content={"detail": "Firebase authentication is not configured."})
                    decoded = auth.verify_id_token(firebase_token)
                    verified_phone = str(decoded.get("phone_number") or "")
                    normalized_verified = "".join(ch for ch in verified_phone if ch.isdigit())
                    normalized_phone = "".join(ch for ch in phone if ch.isdigit())
                    if not normalized_phone or not normalized_verified.endswith(normalized_phone):
                        return JSONResponse(status_code=403, content={"detail": "Verified phone number does not match checkout phone number."})
                except Exception:
                    return JSONResponse(status_code=401, content={"detail": "Invalid or expired Firebase verification token."})

        # Phone numbers alone are not sufficient credentials for guest tracking.
        track_match = _GUEST_TRACK_RE.match(path) if request.method == "GET" else None
        if track_match:
            order_id = int(track_match.group(1))
            phone = request.query_params.get("phone", "").strip()
            token = request.headers.get("X-Guest-Tracking-Token", "").strip()
            expected = _tracking_token(order_id, phone) if phone else ""
            if not token or not expected or not hmac.compare_digest(token, expected):
                return JSONResponse(status_code=403, content={"detail": "Valid guest tracking credentials are required."})

        # Enforce a monotonic order state machine before the existing owner
        # handler mutates inventory, sales and invoices.
        owner_action_match = _OWNER_ACTION_RE.match(path) if request.method == "POST" else None
        owner_id = _authorized_owner_id(request) if owner_action_match else None
        if owner_action_match and owner_id is not None:
            order_id = int(owner_action_match.group(1))
            action = request.query_params.get("action", "").upper()
            db = sessionLocal()
            try:
                # Do not reveal another shop's order state through this pre-check.
                order = db.query(OnlineOrder).filter(
                    OnlineOrder.id == order_id,
                    OnlineOrder.shop_id == owner_id,
                ).first()
                if order:
                    allowed = {
                        "PENDING": {"ACCEPT", "REJECT"},
                        "ACCEPTED": {"DISPATCH"},
                        "DISPATCHED": {"DELIVER"},
                        "DELIVERED": set(),
                        "REJECTED": set(),
                    }
                    if action not in allowed.get(order.order_status, set()):
                        return JSONResponse(
                            status_code=409,
                            content={"detail": f"Invalid order transition: {order.order_status} -> {action or 'UNKNOWN'}."},
                        )
            finally:
                db.close()

        response = await call_next(request)

        # Add a non-guessable tracking credential to successful guest orders.
        if guest_order and response.status_code < 300 and guest_payload:
            try:
                body = b"".join([chunk async for chunk in response.body_iterator])
                payload = json.loads(body.decode("utf-8"))
                order_id = int(payload["order_id"])
                phone = str(guest_payload["phone"]).strip()
                payload["tracking_token"] = _tracking_token(order_id, phone)
                return _json_response_like(response, payload)
            except Exception:
                return response

        return response
