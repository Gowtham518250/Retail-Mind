"""Agent voice recognition must not be biased by the shop product catalogue."""
import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

import pytest

import voice_asr_guard
from agentic import routes as routes_module


class _Upload:
    filename = "owner-voice.wav"
    content_type = "audio/wav"

    async def read(self, _limit):
        return b"fake-audio-bytes"


def test_agent_voice_uses_catalog_blind_asr_and_preserves_detected_language(monkeypatch):
    monkeypatch.setenv("RETAIL_MIND_AGENT_ENABLED", "true")
    monkeypatch.setattr(routes_module, "resolve_shop_id", lambda _user: 42)
    monkeypatch.setattr(
        routes_module,
        "_require_agent_access",
        lambda _db, _shop_id, _feature: {
            "access": {"assistant_enabled": True, "voice_enabled": True, "actions_enabled": False}
        },
    )

    captured = {"asr_calls": []}

    async def fake_run_in_threadpool(function, **kwargs):
        captured["transcriber"] = function
        captured["asr_calls"].append(kwargs)
        return {
            "transcript": "ఒక సబ్బు 30",
            "language_code": "te-IN",
            "model": "saaras:v4",
        }

    def fake_assess(payload, *, catalog_names):
        captured["assessment_catalog_names"] = catalog_names
        return SimpleNamespace(accepted=True, text=payload["text"])

    async def fake_chat_turn(db, *, shop_id, message, conversation_id, language_code, allow_actions, platform_enabled=None, **_kwargs):
        captured["chat"] = {
            "shop_id": shop_id,
            "message": message,
            "conversation_id": conversation_id,
            "language_code": language_code,
            "allow_actions": allow_actions,
        }
        return {"success": True, "response": "Draft received"}

    async def fake_validated_upload(upload, *, max_bytes, default_filename):
        assert max_bytes == routes_module._MAX_AUDIO_BYTES
        return b"fake-audio-bytes", "owner-voice.wav", "audio/wav", 1200

    monkeypatch.setattr(routes_module, "read_validated_audio_upload", fake_validated_upload)
    monkeypatch.setattr(routes_module, "run_in_threadpool", fake_run_in_threadpool)
    monkeypatch.setattr(voice_asr_guard, "assess_transcription", fake_assess)
    monkeypatch.setattr(routes_module, "run_chat_turn", fake_chat_turn)

    result = asyncio.run(routes_module.agent_voice(
        _Upload(),
        conversation_id=None,
        language_code="auto",
        current_user={"id": 42},
        db=object(),
    ))

    assert captured["transcriber"] is routes_module.transcribe_with_sarvam
    assert [item["mode"] for item in captured["asr_calls"]] == ["codemix", "transcribe"]
    assert all(item["keyterms"] == [] for item in captured["asr_calls"])
    assert captured["assessment_catalog_names"] == []
    assert captured["chat"] == {
        "shop_id": 42,
        "message": "ఒక సబ్బు 30",
        "conversation_id": None,
        "language_code": "te",
        "allow_actions": False,
    }
    assert result["transcription"]["transcript"] == "ఒక సబ్బు 30"
    assert result["transcription"]["provider"] == "Sarvam AI"
    assert result["transcription"]["accuracy_verification"]["status"] == "matched"
    assert result["transcription"]["accuracy_verification"]["modes"] == ["codemix", "transcribe"]


@pytest.mark.parametrize(
    "provider_status,expected",
    [
        (401, 502), (403, 502), (429, 429), (408, 504), (504, 504),
        (500, 502), (502, 502), (None, 503), (200, 503), ("bad-status", 503),
    ],
)
def test_provider_status_never_leaks_provider_auth_errors_as_user_auth(provider_status, expected):
    assert routes_module._safe_provider_status(provider_status) == expected


def test_agent_voice_numeric_disagreement_stops_before_chat(monkeypatch):
    monkeypatch.setenv("RETAIL_MIND_AGENT_ENABLED", "true")
    monkeypatch.setattr(routes_module, "resolve_shop_id", lambda _user: 42)
    monkeypatch.setattr(
        routes_module,
        "_require_agent_access",
        lambda _db, _shop_id, _feature: {
            "access": {"assistant_enabled": True, "voice_enabled": True, "actions_enabled": True}
        },
    )
    calls = []

    async def fake_validated_upload(upload, *, max_bytes, default_filename):
        return b"fake-audio", "owner-voice.wav", "audio/wav", 1000

    async def fake_transcribe(function, **kwargs):
        calls.append(kwargs["mode"])
        number = "2" if kwargs["mode"] == "codemix" else "3"
        return {
            "transcript": f"show stock for {number} shops",
            "language_code": "en-IN",
            "model": "saaras:v4",
        }

    async def unexpected_chat(*_args, **_kwargs):
        raise AssertionError("agent must not run when ASR numeric checks disagree")

    monkeypatch.setattr(routes_module, "read_validated_audio_upload", fake_validated_upload)
    monkeypatch.setattr(routes_module, "run_in_threadpool", fake_transcribe)
    monkeypatch.setattr(routes_module, "run_chat_turn", unexpected_chat)

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes_module.agent_voice(
            _Upload(),
            conversation_id=None,
            language_code="auto",
            current_user={"id": 42},
            db=object(),
        ))
    assert exc.value.status_code == 422
    assert calls == ["codemix", "transcribe"]


def _prepare_agent_voice_failure(monkeypatch, error):
    from fastapi import HTTPException

    monkeypatch.setattr(routes_module, "resolve_shop_id", lambda _user: 42)
    monkeypatch.setattr(
        routes_module,
        "_require_agent_access",
        lambda _db, _shop_id, _feature: {
            "access": {"assistant_enabled": True, "voice_enabled": True, "actions_enabled": False}
        },
    )

    async def fake_validated_upload(*_args, **_kwargs):
        return b"fake-audio", "owner-voice.wav", "audio/wav", 1000

    async def fake_transcriber(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(routes_module, "read_validated_audio_upload", fake_validated_upload)
    monkeypatch.setattr(routes_module, "run_in_threadpool", fake_transcriber)
    return HTTPException


def test_agent_voice_preserves_local_no_speech_422(monkeypatch):
    from sarvam_speech import SarvamSpeechError

    http_exception = _prepare_agent_voice_failure(
        monkeypatch,
        SarvamSpeechError(422, "Sarvam returned an empty transcript", is_no_speech=True),
    )

    with pytest.raises(http_exception) as exc:
        asyncio.run(routes_module.agent_voice(
            _Upload(),
            conversation_id=None,
            language_code="auto",
            current_user={"id": 42},
            db=object(),
        ))

    assert exc.value.status_code == 422


def test_agent_voice_maps_provider_422_to_service_error(monkeypatch):
    from sarvam_speech import SarvamSpeechError

    http_exception = _prepare_agent_voice_failure(
        monkeypatch,
        SarvamSpeechError(422, "provider rejected audio"),
    )

    with pytest.raises(http_exception) as exc:
        asyncio.run(routes_module.agent_voice(
            _Upload(),
            conversation_id=None,
            language_code="auto",
            current_user={"id": 42},
            db=object(),
        ))

    assert exc.value.status_code == 502
