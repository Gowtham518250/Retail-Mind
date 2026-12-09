"""Regression tests for server-measured voice recording duration."""
import asyncio
import io
import wave

import pytest
from fastapi import HTTPException, UploadFile

from voice_audio_validation import read_validated_audio_upload


def wav_bytes(seconds: float) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(b"\x00\x00" * int(8000 * seconds))
    return buffer.getvalue()


def upload(data: bytes):
    return UploadFile(filename="recording.wav", file=io.BytesIO(data), headers={"content-type": "audio/wav"})


def test_duration_is_measured_from_audio_payload():
    content, filename, mime, duration_ms = asyncio.run(
        read_validated_audio_upload(upload(wav_bytes(2.25)), max_bytes=1024 * 1024)
    )
    assert content
    assert filename == "recording.wav"
    assert mime == "audio/wav"
    assert duration_ms == 2250


def test_exactly_30_seconds_is_allowed():
    _, _, _, duration_ms = asyncio.run(
        read_validated_audio_upload(upload(wav_bytes(30)), max_bytes=2 * 1024 * 1024)
    )
    assert duration_ms == 30000


def test_over_30_seconds_is_rejected():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(read_validated_audio_upload(upload(wav_bytes(30.1)), max_bytes=2 * 1024 * 1024))
    assert exc.value.status_code == 422
    assert "30 seconds" in exc.value.detail


def test_fake_audio_is_rejected_even_with_audio_content_type():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(read_validated_audio_upload(upload(b"not audio"), max_bytes=1024))
    assert exc.value.status_code in {415, 422}


def test_size_limit_is_checked_before_media_parse():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(read_validated_audio_upload(upload(wav_bytes(1)), max_bytes=8))
    assert exc.value.status_code == 413
