"""Owner-authenticated Retail Mind AI assistant API."""
from __future__ import annotations

import os
import uuid
import time
import logging
from datetime import datetime, timezone
from datetime_utils import utc_now_naive
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import text
from zoneinfo import ZoneInfo
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from db import get_db
from models import AgentConversation, AgentPendingAction
from security import owner_only, resolve_shop_id
from subscription_entitlements import get_shop_entitlements, feature_is_allowed
from sarvam_speech import SarvamSpeechError, app_language_code, transcribe_with_sarvam

from .registry import list_capabilities
from .access import resolve_agent_access
from sarvam_tts import SarvamTTSError, synthesize_with_sarvam
from voice_audio_validation import read_validated_audio_upload

from .service import (
    confirm_agent_action as confirm_agent_action_service,
    delete_conversation,
    get_conversation_messages,
    list_conversations,
    run_chat_turn,
)

router = APIRouter(prefix="/api/agent", tags=["Retail Mind Agent"])

_ALLOWED_AUDIO_TYPES = {
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/webm",
    "audio/aac",
    "audio/flac",
}
_MAX_AUDIO_BYTES = 8 * 1024 * 1024


def _parse_conversation_id(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("conversation_id must be a UUID") from exc


def _parse_draft_id(value: str) -> str:
    try:
        parsed = _parse_conversation_id(value)
        if not parsed:
            raise ValueError("draft_id is required")
        return parsed
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="draft_id must be a valid UUID.") from exc


class AgentChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=3000)
    conversation_id: Optional[str] = None
    language_code: str = Field(default="auto", max_length=16)

    @field_validator("conversation_id")
    @classmethod
    def validate_conversation_id(cls, value):
        return _parse_conversation_id(value)

    @field_validator("message")
    @classmethod
    def clean_message(cls, value):
        cleaned = " ".join(str(value or "").split())
        if not cleaned:
            raise ValueError("message cannot be blank")
        return cleaned


class AgentConfirmRequest(BaseModel):
    preview_hash: str = Field(..., min_length=64, max_length=64)
    worker_pin: Optional[str] = Field(
        default=None,
        pattern=r"^[0-9]{4}$",
        description="Required only when confirming CREATE_WORKER; enter through the secure owner confirmation form, never AI chat.",
    )


class BillDraftItem(BaseModel):
    product_name: str = Field(default="", max_length=120)
    quantity: Optional[float] = None
    unit: Optional[str] = Field(default=None, max_length=20)
    unit_price: Optional[float] = None


class BillDraftSubmit(BaseModel):
    conversation_id: str = Field(..., min_length=1, max_length=64)

    @field_validator("conversation_id")
    @classmethod
    def validate_conversation_id(cls, value):
        return _parse_conversation_id(value)

    customer_name: Optional[str] = Field(default=None, max_length=100)
    customer_phone: Optional[str] = Field(default=None, max_length=20)
    items: list[BillDraftItem] = Field(default_factory=list, max_length=30)


class DraftSubmit(BaseModel):
    conversation_id: str = Field(..., min_length=1, max_length=64)
    draft_type: str = Field(..., min_length=1, max_length=40)
    values: dict = Field(default_factory=dict)
    items: Optional[list] = None
    steps: Optional[list] = None
    draft_id: Optional[str] = None

    @field_validator("conversation_id")
    @classmethod
    def validate_conversation_id(cls, value):
        return _parse_conversation_id(value)

    @field_validator("values")
    @classmethod
    def limit_values(cls, value):
        if len(value) > 20:
            raise ValueError("too many fields")
        return value


class AgentSpeechRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1800)
    language_code: str = Field(default="en", min_length=2, max_length=8)

    @field_validator("text")
    @classmethod
    def validate_speech_text(cls, value):
        cleaned = " ".join(str(value or "").split())
        if not cleaned:
            raise ValueError("text cannot be blank")
        return cleaned


class AgentSettingsUpdate(BaseModel):
    """Per-shop preferences; secrets and provider settings stay platform-owned."""

    model_config = {"extra": "forbid"}

    assistant_enabled: Optional[bool] = None
    voice_enabled: Optional[bool] = None
    actions_enabled: Optional[bool] = None


def _platform_agent_config(db: Session, shop_id: int) -> dict:
    """Resolve platform availability globally or for an explicitly allowlisted owner.

    The owner allowlists are deliberately separate from subscription entitlements:
    a paid plan alone must never turn on a platform-managed AI provider.
    """
    globally_enabled = os.getenv("RETAIL_MIND_AGENT_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }
    allowed_owner_ids = {
        value.strip()
        for value in os.getenv("RETAIL_MIND_AGENT_ENABLED_OWNER_IDS", "").split(",")
        if value.strip()
    }
    allowed_owner_emails = {
        value.strip().casefold()
        for value in os.getenv("RETAIL_MIND_AGENT_ENABLED_OWNER_EMAILS", "").split(",")
        if value.strip()
    }

    owner_email = db.execute(text("""
        SELECT lower(trim(email)) AS email
        FROM user_details
        WHERE id = :shop_id
        LIMIT 1
    """), {"shop_id": shop_id}).scalar()
    owner_allowlisted = (
        str(shop_id) in allowed_owner_ids
        or str(owner_email or "").strip().casefold() in allowed_owner_emails
    )
    return {
        "master_enabled": bool(globally_enabled or owner_allowlisted),
        "owner_allowlisted": bool(owner_allowlisted),
        "groq_configured": bool((os.getenv("GROQ_API_KEY") or "").strip()),
        "sarvam_configured": bool((os.getenv("SARVAM_API_KEY") or "").strip()),
    }


def _read_agent_preferences(db: Session, shop_id: int) -> dict:
    row = db.execute(text("""
        SELECT assistant_enabled, voice_enabled, actions_enabled
        FROM rm_shop_agent_settings
        WHERE shop_id = :shop_id
    """), {"shop_id": shop_id}).mappings().first()
    if not row:
        return {
            "assistant_enabled": False,
            "voice_enabled": False,
            "actions_enabled": False,
        }
    return {
        "assistant_enabled": bool(row["assistant_enabled"]),
        "voice_enabled": bool(row["voice_enabled"]),
        "actions_enabled": bool(row["actions_enabled"]),
    }


def _build_agent_control_snapshot(db: Session, shop_id: int) -> dict:
    entitlement = get_shop_entitlements(db, shop_id)
    preferences = _read_agent_preferences(db, shop_id)
    platform = _platform_agent_config(db, shop_id)
    access = resolve_agent_access(
        platform_enabled=platform["master_enabled"],
        groq_configured=platform["groq_configured"],
        sarvam_configured=platform["sarvam_configured"],
        entitlement=entitlement,
        preferences=preferences,
    )

    usage_date = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    usage_row = db.execute(text("""
        SELECT used_count, reserved_count
        FROM rm_ai_daily_usage
        WHERE shop_id = :shop_id AND usage_date = :usage_date
    """), {"shop_id": shop_id, "usage_date": usage_date}).mappings().first()
    used = int(usage_row["used_count"] or 0) if usage_row else 0
    reserved = int(usage_row["reserved_count"] or 0) if usage_row else 0
    daily_limit = int(entitlement.get("daily_ai_query_limit") or 0)

    capabilities = list_capabilities()
    for capability in capabilities:
        name = str(capability.get("name") or "")
        if name.startswith("voice."):
            allowed = access["voice_enabled"]
        elif capability.get("requires_confirmation"):
            allowed = access["actions_enabled"]
        else:
            allowed = access["assistant_enabled"]
        capability["enabled"] = bool(
            capability.get("implemented")
            and capability.get("configured")
            and allowed
        )

    return {
        "status": access["status"],
        "execution_enabled": access["assistant_enabled"],
        "platform": platform,
        "plan": {
            "plan_code": entitlement["plan_code"],
            "plan_name": entitlement["plan_name"],
            "status": entitlement["status"],
            "features": entitlement.get("features", {}),
            "daily_ai_query_limit": daily_limit,
        },
        "settings": preferences,
        "entitlements": access["plan_access"],
        "access": {
            "assistant_enabled": access["assistant_enabled"],
            "voice_enabled": access["voice_enabled"],
            "actions_enabled": access["actions_enabled"],
        },
        "usage": {
            "used": used,
            "reserved": reserved,
            "daily_limit": daily_limit,
            "remaining": max(0, daily_limit - used - reserved),
            "reset_timezone": "Asia/Kolkata",
        },
        "capabilities": capabilities,
        "safety": {
            "owner_access_required": True,
            "shop_id_source": "authenticated_owner_access_token",
            "llm_direct_database_access": False,
            "llm_direct_http_or_shell_access": False,
            "financial_writes_require_separate_confirmation": True,
            "invoice_write_path": "existing_invoices_billing_create",
            "invoice_stock_verification": True,
            "pending_bill_preview_ttl_seconds": 300,
        },
    }


def _require_agent_access(db: Session, shop_id: int, feature: str = "assistant") -> dict:
    snapshot = _build_agent_control_snapshot(db, shop_id)
    platform = snapshot["platform"]
    settings = snapshot["settings"]
    entitlements = snapshot["entitlements"]

    if not platform["master_enabled"]:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "AGENT_PLATFORM_DISABLED",
                "message": "The Retail Mind AI assistant is not enabled by the platform yet.",
            },
        )
    if not platform["groq_configured"]:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "AGENT_PROVIDER_NOT_CONFIGURED",
                "message": "The AI provider is not configured on this deployment.",
            },
        )

    if not entitlements["assistant"]:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SUBSCRIPTION_REQUIRED",
                "feature": "ai_agent",
                "current_plan": snapshot["plan"]["plan_code"],
                "message": "The AI assistant is not included in your current plan.",
                "upgrade_path": "/subscriptions",
            },
        )
    if not settings["assistant_enabled"]:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "AGENT_DISABLED_BY_OWNER",
                "message": "Enable the AI assistant in Agent Control Center to continue.",
            },
        )

    if feature == "voice":
        if not entitlements["voice"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "SUBSCRIPTION_REQUIRED",
                    "feature": "ai_agent_voice",
                    "current_plan": snapshot["plan"]["plan_code"],
                    "message": "Voice assistant access is not included in your current plan.",
                    "upgrade_path": "/subscriptions",
                },
            )
        if not settings["voice_enabled"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "AGENT_VOICE_DISABLED_BY_OWNER",
                    "message": "Enable voice assistance in Agent Control Center to use voice.",
                },
            )
        if not platform["sarvam_configured"]:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "AGENT_VOICE_PROVIDER_NOT_CONFIGURED",
                    "message": "The voice provider is not configured on this deployment.",
                },
            )

    if feature == "actions":
        if not entitlements["actions"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "SUBSCRIPTION_REQUIRED",
                    "feature": "ai_agent_actions",
                    "current_plan": snapshot["plan"]["plan_code"],
                    "message": "AI business operations are not included in your current plan.",
                    "upgrade_path": "/subscriptions",
                },
            )
        if not settings["actions_enabled"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "AGENT_ACTIONS_DISABLED_BY_OWNER",
                    "message": "Enable business operations in Agent Control Center to prepare actions.",
                },
            )
    return snapshot


@router.get("/capabilities")
def get_agent_capabilities(
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Return provider, subscription, owner opt-in and usage status."""
    return _build_agent_control_snapshot(db, resolve_shop_id(current_user))


@router.get("/control-center")
def get_agent_control_center(
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Detailed control-center payload for the authenticated shop owner."""
    return _build_agent_control_snapshot(db, resolve_shop_id(current_user))


@router.put("/settings")
def update_agent_settings(
    data: AgentSettingsUpdate,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Persist per-shop opt-ins; each enabled capability remains plan-gated."""
    shop_id = resolve_shop_id(current_user)
    updates = data.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=422, detail="Provide at least one agent setting to update.")

    entitlement = get_shop_entitlements(db, shop_id)
    feature_for_setting = {
        "assistant_enabled": "ai_agent",
        "voice_enabled": "ai_agent_voice",
        "actions_enabled": "ai_agent_actions",
    }
    for setting_name, requested in updates.items():
        if requested is True:
            feature_name = feature_for_setting[setting_name]
            if not feature_is_allowed(entitlement, feature_name):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "SUBSCRIPTION_REQUIRED",
                        "feature": feature_name,
                        "current_plan": entitlement["plan_code"],
                        "message": "This AI capability is not included in your current plan.",
                        "upgrade_path": "/subscriptions",
                    },
                )

    current = _read_agent_preferences(db, shop_id)
    current.update(updates)

    # The parent assistant must be enabled before its optional modes. Turning
    # the parent off cascades off voice and business operations as well.
    if updates.get("assistant_enabled") is False:
        current["voice_enabled"] = False
        current["actions_enabled"] = False
    elif (
        updates.get("voice_enabled") is True or updates.get("actions_enabled") is True
    ) and current["assistant_enabled"] is not True:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "AGENT_ASSISTANT_REQUIRED",
                "message": "Enable the AI shop assistant before enabling voice or business operations.",
            },
        )

    db.execute(text("""
        INSERT INTO rm_shop_agent_settings (
            shop_id, assistant_enabled, voice_enabled, actions_enabled
        )
        VALUES (
            :shop_id, :assistant_enabled, :voice_enabled, :actions_enabled
        )
        ON CONFLICT (shop_id) DO UPDATE SET
            assistant_enabled = EXCLUDED.assistant_enabled,
            voice_enabled = EXCLUDED.voice_enabled,
            actions_enabled = EXCLUDED.actions_enabled,
            updated_at = NOW()
    """), {
        "shop_id": shop_id,
        "assistant_enabled": current["assistant_enabled"],
        "voice_enabled": current["voice_enabled"],
        "actions_enabled": current["actions_enabled"],
    })
    db.commit()
    return _build_agent_control_snapshot(db, shop_id)


def _safe_provider_status(status_code) -> int:
    """Map provider failures without confusing provider credentials with user auth.

    A Sarvam 401/403 means the server's provider credentials or provider
    permissions failed; returning those codes can make the app log the owner out.
    """
    try:
        code = int(status_code)
    except (TypeError, ValueError, OverflowError):
        return 503
    if code == 429:
        return 429
    if code in (408, 504):
        return 504
    if code < 400 or code > 599:
        return 503
    return 502


@router.post("/chat")
async def agent_chat(
    data: AgentChatRequest,
    request: Request = None,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = resolve_shop_id(current_user)
    snapshot = _require_agent_access(db, shop_id, "assistant")
    return await run_chat_turn(
        db,
        shop_id=shop_id,
        message=data.message,
        conversation_id=data.conversation_id,
        language_code=data.language_code,
        allow_actions=snapshot["access"]["actions_enabled"],
        http_request=request,
        platform_enabled=(snapshot.get("platform") or {}).get("master_enabled"),
    )


@router.post("/voice")
async def agent_voice(
    audio: UploadFile = File(...),
    request: Request = None,
    conversation_id: Optional[str] = Form(None),
    language_code: str = Form("auto", max_length=16),
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Transcribe a short owner voice request using the existing Sarvam adapter."""
    route_started = time.perf_counter()
    access_started = route_started
    shop_id = resolve_shop_id(current_user)
    snapshot = _require_agent_access(db, shop_id, "voice")
    access_ms = (time.perf_counter() - access_started) * 1000.0
    try:
        conversation_id = _parse_conversation_id(conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    upload_started = time.perf_counter()
    payload, filename, content_type, _duration_ms = await read_validated_audio_upload(
        audio, max_bytes=_MAX_AUDIO_BYTES, default_filename="owner-voice.wav"
    )
    upload_ms = (time.perf_counter() - upload_started) * 1000.0

    try:
        if request is not None and os.getenv("SARVAM_API_KEY"):
            request.state.ai_provider_started = True
        # Do not bias the speech recognizer with this shop's product catalog.
        # The follow-on chat/voice-billing AI must first understand what the
        # owner actually said; inventory lookup belongs after extraction.
        from inventory import _ASR_NO_SPEECH_MESSAGE, _voice_billing_asr_numeric_signature
        from voice_asr_guard import assess_transcription

        asr_started = time.perf_counter()
        transcription = await run_in_threadpool(
            transcribe_with_sarvam,
            audio_bytes=payload,
            filename=filename[:120],
            content_type=content_type,
            language_code=language_code,
            keyterms=[],
            mode="codemix",
        )
        asr_ms = (time.perf_counter() - asr_started) * 1000.0

        primary_transcript = str(transcription.get("transcript") or "").strip()
        verdict = assess_transcription({"text": primary_transcript}, catalog_names=[])
        if not verdict.accepted:
            raise HTTPException(status_code=422, detail=_ASR_NO_SPEECH_MESSAGE)

        verification_started = time.perf_counter()
        verification = await run_in_threadpool(
            transcribe_with_sarvam,
            audio_bytes=payload,
            filename=filename[:120],
            content_type=content_type,
            language_code=language_code,
            keyterms=[],
            mode="transcribe",
        )
        verification_ms = (time.perf_counter() - verification_started) * 1000.0
        verification_verdict = assess_transcription(
            {"text": str(verification.get("transcript") or "")},
            catalog_names=[],
        )
        if not verification_verdict.accepted:
            raise HTTPException(
                status_code=422,
                detail="The second speech check could not verify this recording. Please record it again clearly.",
            )

        detected_language = app_language_code(transcription.get("language_code")) or ""
        verification_language = app_language_code(verification.get("language_code")) or ""
        language_agreed = bool(detected_language and verification_language and detected_language == verification_language)
        primary_numbers = _voice_billing_asr_numeric_signature(verdict.text)
        verification_numbers = _voice_billing_asr_numeric_signature(verification_verdict.text)
        numbers_agreed = primary_numbers == verification_numbers
        if not language_agreed or not numbers_agreed:
            logging.getLogger(__name__).warning(
                "AGENT_VOICE_ASR_DISAGREEMENT language_agreed=%s numbers_agreed=%s",
                language_agreed,
                numbers_agreed,
            )
            raise HTTPException(
                status_code=422,
                detail="The two speech checks disagreed about the spoken language or numbers. Please record the request again clearly.",
            )
        transcript = verdict.text
    except SarvamSpeechError as exc:
        if getattr(exc, "is_no_speech", False):
            raise HTTPException(status_code=422, detail=_ASR_NO_SPEECH_MESSAGE) from exc
        status = _safe_provider_status(exc.status_code)
        logging.getLogger(__name__).warning(
            "AGENT_VOICE_TIMING stage=asr_failed access_ms=%.1f upload_ms=%.1f total_ms=%.1f provider_status=%s",
            access_ms,
            upload_ms,
            (time.perf_counter() - route_started) * 1000.0,
            exc.status_code,
        )
        raise HTTPException(status_code=status, detail="Voice transcription is temporarily unavailable.") from exc

    detected_language = detected_language or language_code
    effective_language = language_code
    if language_code.strip().lower() in {"", "auto", "und"} and detected_language:
        effective_language = detected_language
    # Sarvam was already marked as started above; if this call succeeds,
    # any subsequent Groq call is within the same billable request.
    agent_started = time.perf_counter()
    try:
        result = await run_chat_turn(
            db,
            shop_id=shop_id,
            message=transcript,
            conversation_id=conversation_id,
            language_code=effective_language,
            allow_actions=snapshot["access"]["actions_enabled"],
            platform_enabled=(snapshot.get("platform") or {}).get("master_enabled"),
            source_channel="voice",
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "AGENT_VOICE_TIMING stage=agent_failed access_ms=%.1f upload_ms=%.1f asr_ms=%.1f agent_ms=%.1f total_ms=%.1f exception=%s",
            access_ms,
            upload_ms,
            asr_ms,
            (time.perf_counter() - agent_started) * 1000.0,
            (time.perf_counter() - route_started) * 1000.0,
            type(exc).__name__,
        )
        raise
    agent_ms = (time.perf_counter() - agent_started) * 1000.0
    logging.getLogger(__name__).info(
        "AGENT_VOICE_TIMING access_ms=%.1f upload_ms=%.1f asr_ms=%.1f verification_ms=%.1f agent_ms=%.1f total_ms=%.1f provider=%s model=%s language=%s",
        access_ms,
        upload_ms,
        asr_ms,
        verification_ms,
        agent_ms,
        (time.perf_counter() - route_started) * 1000.0,
        transcription.get("provider"),
        transcription.get("model"),
        detected_language or "unknown",
    )
    result["transcription"] = {
        "transcript": transcript,
        "language_code": detected_language,
        "provider": "Sarvam AI",
        "verification_model": verification.get("model"),
        "accuracy_verification": {
            "status": "matched",
            "modes": ["codemix", "transcribe"],
            "numeric_evidence_present": bool(primary_numbers),
            "language_agreed": language_agreed,
        },
    }
    return result


@router.post("/speech")
async def agent_speech(
    data: AgentSpeechRequest,
    request: Request = None,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Synthesize a bounded assistant response as a WAV stream."""
    route_started = time.perf_counter()
    access_started = route_started
    _require_agent_access(db, resolve_shop_id(current_user), "voice")
    access_ms = (time.perf_counter() - access_started) * 1000.0
    if request is not None and os.getenv("SARVAM_API_KEY"):
        request.state.ai_provider_started = True
    synthesis_started = time.perf_counter()
    try:
        result = await run_in_threadpool(
            synthesize_with_sarvam,
            text=data.text,
            language_code=data.language_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SarvamTTSError as exc:
        status = _safe_provider_status(exc.status_code)
        logging.getLogger(__name__).warning(
            "AGENT_SPEECH_TIMING stage=provider_failed access_ms=%.1f synthesis_ms=%.1f total_ms=%.1f provider_status=%s",
            access_ms,
            (time.perf_counter() - synthesis_started) * 1000.0,
            (time.perf_counter() - route_started) * 1000.0,
            exc.status_code,
        )
        raise HTTPException(status_code=status, detail="Speech synthesis is temporarily unavailable.") from exc

    synthesis_ms = (time.perf_counter() - synthesis_started) * 1000.0
    logging.getLogger(__name__).info(
        "AGENT_SPEECH_TIMING access_ms=%.1f synthesis_ms=%.1f total_ms=%.1f model=%s language=%s text_chars=%s audio_bytes=%s",
        access_ms,
        synthesis_ms,
        (time.perf_counter() - route_started) * 1000.0,
        result.get("model"),
        result.get("language_code"),
        len(data.text),
        len(result.get("audio_bytes") or b""),
    )
    return Response(
        content=result["audio_bytes"],
        media_type=result["content_type"],
        headers={
            "Cache-Control": "no-store",
            "X-Speech-Language": result["language_code"],
            "X-Speech-Model": result["model"],
            "X-Speech-Request-ID": result["request_id"],
        },
    )


@router.get("/conversations")
def agent_conversations(
    limit: int = Query(30, ge=1, le=50),
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    return list_conversations(db, shop_id=resolve_shop_id(current_user), limit=limit)


@router.get("/conversations/{conversation_id}/messages")
def agent_conversation_messages(
    conversation_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100000),
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    conversation_id = _parse_conversation_id(conversation_id)
    return get_conversation_messages(
        db,
        shop_id=resolve_shop_id(current_user),
        conversation_id=conversation_id,
        limit=limit,
        offset=offset,
    )


@router.delete("/conversations/{conversation_id}")
def agent_delete_conversation(
    conversation_id: str,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    conversation_id = _parse_conversation_id(conversation_id)
    return delete_conversation(
        db,
        shop_id=resolve_shop_id(current_user),
        conversation_id=conversation_id,
    )


@router.get("/actions/pending")
def agent_pending_actions(
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    shop_id = resolve_shop_id(current_user)
    rows = (
        db.query(AgentPendingAction)
        .filter(
            AgentPendingAction.user_id == shop_id,
            AgentPendingAction.status == "PENDING",
            AgentPendingAction.expires_at > datetime.now(timezone.utc).replace(tzinfo=None),
        )
        .order_by(AgentPendingAction.created_at.desc())
        .limit(30)
        .all()
    )
    return {
        "actions": [
            {
                "action_id": row.id,
                "action_type": row.action_type,
                "status": row.status,
                "preview_hash": row.preview_hash,
                "preview": row.preview,
                "expires_at": row.expires_at.isoformat() if row.expires_at else None,
            }
            for row in rows
        ]
    }


@router.post("/bill-draft/submit")
def submit_bill_draft(
    data: BillDraftSubmit,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Turn owner-edited draft fields into the normal confirmable bill preview."""
    from .tools import build_bill_from_fields

    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    owns_conversation = db.query(AgentConversation.id).filter(
        AgentConversation.id == data.conversation_id,
        AgentConversation.user_id == shop_id,
    ).first()
    if not owns_conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    result = build_bill_from_fields(
        db, shop_id, data.conversation_id, data.model_dump()
    )
    if not result.get("success"):
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail={
                "message": result.get("message") or "Please check the bill details.",
                "field_errors": result.get("field_errors") or {},
            },
        )
    db.commit()
    return {
        "success": True,
        "action": {
            "action_id": result["action_id"],
            "status": result.get("status", "PENDING"),
            "preview_hash": result["preview_hash"],
            "preview": result["preview"],
        },
    }


@router.post("/drafts/submit")
def submit_draft_form(
    data: DraftSubmit,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    """Create the normal confirmable preview from an owner-completed form."""
    from .drafts import DraftError, submit_draft

    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    owns_conversation = db.query(AgentConversation.id).filter(
        AgentConversation.id == data.conversation_id,
        AgentConversation.user_id == shop_id,
    ).first()
    if not owns_conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    try:
        result = submit_draft(db, shop_id, data.conversation_id, data.draft_type, data.values, items=data.items, steps=data.steps)
    except DraftError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": exc.message, "field_errors": exc.field_errors},
        ) from exc
    db.commit()
    return {
        "success": True,
        "action": {
            "action_id": result["action_id"],
            "status": result.get("status", "PENDING"),
            "preview_hash": result["preview_hash"],
            "preview": result["preview"],
        },
    }


@router.post("/actions/{action_id}/confirm")
def confirm_agent_action(
    action_id: str,
    data: AgentConfirmRequest,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    try:
        action_id = str(uuid.UUID(action_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail="action_id must be a UUID") from exc
    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    return confirm_agent_action_service(
        db,
        shop_id=shop_id,
        current_user=current_user,
        action_id=action_id,
        supplied_preview_hash=data.preview_hash,
        worker_pin=data.worker_pin,
    )


@router.post("/actions/{action_id}/cancel")
def cancel_agent_action(
    action_id: str,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    try:
        action_id = str(uuid.UUID(action_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail="action_id must be a UUID") from exc
    shop_id = resolve_shop_id(current_user)
    action = db.query(AgentPendingAction).filter(
        AgentPendingAction.id == action_id,
        AgentPendingAction.user_id == shop_id,
    ).with_for_update().first()
    if not action:
        raise HTTPException(status_code=404, detail="Pending action not found.")
    if action.status == "CANCELLED":
        # Retry the best-effort chat outcome write if a previous cancellation
        # committed but the conversation-history append failed.
        from .service import record_action_outcome
        record_action_outcome(
            db,
            shop_id=shop_id,
            action_id=action_id,
            text="Cancelled. Nothing was saved.",
        )
        return {"success": True, "action_id": action_id, "status": "CANCELLED"}
    if action.status == "EXPIRED":
        return {"success": True, "action_id": action_id, "status": "EXPIRED"}
    if action.status != "PENDING":
        raise HTTPException(status_code=409, detail=f"Action cannot be cancelled in state {action.status}.")
    action.status = "CANCELLED"
    action.updated_at = utc_now_naive()
    db.flush()
    db.commit()
    from .service import record_action_outcome
    record_action_outcome(
        db,
        shop_id=shop_id,
        action_id=action_id,
        text="Cancelled. Nothing was saved.",
    )
    return {"success": True, "action_id": action_id, "status": "CANCELLED"}


class UniversalDraftCreate(BaseModel):
    workflow: str = Field(..., min_length=1, max_length=60)
    conversation_id: Optional[str] = None
    values: dict = Field(default_factory=dict)
    items: Optional[list] = None
    steps: Optional[list] = None
    source_channel: str = Field(default="api", max_length=20)

    @field_validator("conversation_id")
    @classmethod
    def validate_conversation_id(cls, value):
        return _parse_conversation_id(value)


class UniversalDraftPatch(BaseModel):
    values: dict = Field(default_factory=dict)
    items: Optional[list] = None
    steps: Optional[list] = None


class UniversalDraftExecute(BaseModel):
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    worker_pin: Optional[str] = Field(
        default=None,
        pattern=r"^[0-9]{4}$",
        description="Required only for CREATE_WORKER draft execution; supply via the secure owner confirmation form, never AI chat.",
    )


@router.get("/drafts")
def list_agent_drafts(
    include_closed: bool = Query(False),
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    from .drafts import list_persistent_drafts
    shop_id = resolve_shop_id(current_user)
    return {"drafts": list_persistent_drafts(db, shop_id=shop_id, include_closed=include_closed)}


@router.post("/drafts")
def create_agent_draft(
    data: UniversalDraftCreate,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    from .drafts import DraftError, create_persistent_draft
    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    try:
        draft = create_persistent_draft(
            db,
            shop_id=shop_id,
            workflow=data.workflow,
            values=data.values,
            items=data.items,
            steps=data.steps,
            conversation_id=data.conversation_id,
            source_channel=data.source_channel,
        )
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc
    return {"success": True, "draft": draft}


@router.get("/drafts/{draft_id}")
def get_agent_draft(
    draft_id: str,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    draft_id = _parse_draft_id(draft_id)
    from .drafts import DraftError, get_persistent_draft
    try:
        return {"draft": get_persistent_draft(db, shop_id=resolve_shop_id(current_user), draft_id=draft_id)}
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc


@router.patch("/drafts/{draft_id}")
@router.put("/drafts/{draft_id}", include_in_schema=False)
def patch_agent_draft(
    draft_id: str,
    data: UniversalDraftPatch,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    draft_id = _parse_draft_id(draft_id)
    from .drafts import DraftError, update_persistent_draft
    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    try:
        draft = update_persistent_draft(
            db,
            shop_id=shop_id,
            draft_id=draft_id,
            values=data.values,
            items=data.items,
            steps=data.steps,
        )
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc
    return {"success": True, "draft": draft}


@router.post("/drafts/{draft_id}/validate")
def validate_agent_draft(
    draft_id: str,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    draft_id = _parse_draft_id(draft_id)
    from .drafts import DraftError, validate_persistent_draft
    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    try:
        return {"success": True, "draft": validate_persistent_draft(db, shop_id=shop_id, draft_id=draft_id)}
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc


@router.post("/drafts/{draft_id}/approve")
def approve_agent_draft(
    draft_id: str,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    draft_id = _parse_draft_id(draft_id)
    from .drafts import DraftError, approve_persistent_draft
    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    try:
        draft = approve_persistent_draft(db, shop_id=shop_id, draft_id=draft_id)
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc
    return {"success": True, "draft": draft, "pending_action": draft.get("pending_action")}


@router.post("/drafts/{draft_id}/execute")
def execute_agent_draft(
    draft_id: str,
    data: Optional[UniversalDraftExecute] = None,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    draft_id = _parse_draft_id(draft_id)
    from .drafts import DraftError, execute_persistent_draft
    shop_id = resolve_shop_id(current_user)
    _require_agent_access(db, shop_id, "actions")
    try:
        return execute_persistent_draft(
            db,
            shop_id=shop_id,
            current_user=current_user,
            draft_id=draft_id,
            idempotency_key=data.idempotency_key if data else None,
            worker_pin=data.worker_pin if data else None,
        )
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc


@router.post("/drafts/{draft_id}/cancel")
def cancel_agent_draft(
    draft_id: str,
    current_user: dict = Depends(owner_only),
    db: Session = Depends(get_db),
):
    draft_id = _parse_draft_id(draft_id)
    from .drafts import DraftError, cancel_persistent_draft
    try:
        return {"success": True, "draft": cancel_persistent_draft(db, shop_id=resolve_shop_id(current_user), draft_id=draft_id)}
    except DraftError as exc:
        raise HTTPException(status_code=422, detail={"message": exc.message, "field_errors": exc.field_errors}) from exc
