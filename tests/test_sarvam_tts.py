"""Latency-oriented Sarvam Bulbul TTS defaults and compatibility tests."""
import base64
from types import SimpleNamespace

import sarvam_tts


def test_default_tts_uses_bulbul_flash_and_matching_speaker(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "audios": [base64.b64encode(b"fake-wav").decode("ascii")],
                "request_id": "tts-test-1",
            }

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return Response()

    monkeypatch.delenv("SARVAM_TTS_MODEL", raising=False)
    monkeypatch.delenv("SARVAM_TTS_SPEAKER", raising=False)
    monkeypatch.setattr(sarvam_tts.httpx, "post", fake_post)

    result = sarvam_tts.synthesize_with_sarvam(
        text="Your invoice is ready.",
        language_code="en",
        api_key="test-api-key",
    )

    assert captured["url"] == sarvam_tts.SARVAM_TTS_URL
    assert captured["json"]["model"] == "bulbul:v4-flash"
    assert captured["json"]["speaker"] == "shubh_enhi_ads"
    assert result["audio_bytes"] == b"fake-wav"
    assert result["model"] == "bulbul:v4-flash"


def test_legacy_speaker_without_model_keeps_v3_compatibility(monkeypatch):
    model, speaker = sarvam_tts._resolve_tts_model_and_speaker(
        model_setting=None,
        speaker_setting="Shubh",
    )
    assert model == "bulbul:v3"
    assert speaker == "shubh"


def test_explicit_tts_model_and_speaker_override_defaults():
    model, speaker = sarvam_tts._resolve_tts_model_and_speaker(
        model_setting="bulbul:v4-flash",
        speaker_setting="shubh_enhi_ads",
    )
    assert model == "bulbul:v4-flash"
    assert speaker == "shubh_enhi_ads"


def test_v3_default_speaker_is_preserved_for_explicit_legacy_model():
    model, speaker = sarvam_tts._resolve_tts_model_and_speaker(
        model_setting="bulbul:v3",
        speaker_setting=None,
    )
    assert model == "bulbul:v3"
    assert speaker == "shubh"
