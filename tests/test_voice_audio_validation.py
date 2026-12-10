"""Regression tests for server-measured voice recording duration."""
import asyncio
import io
import struct
import wave
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from voice_audio_validation import (
    _wav_duration_seconds,
    _mp4_duration_seconds,
    measure_audio,
    read_validated_audio_upload,
)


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


def mp4_box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def mp4_with_zero_header_and_stts(seconds: int = 2) -> bytes:
    ftyp = mp4_box(b"ftyp", b"M4A " + b"\x00\x00\x00\x00" + b"M4A ")
    # version/flags + creation + modification + timescale + zero duration + language/predefined
    mdhd = mp4_box(b"mdhd", b"\x00\x00\x00\x00" + b"\x00" * 8 + struct.pack(">II", 1024, 0) + b"\x00\x00\x00\x00")
    stts = mp4_box(b"stts", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + struct.pack(">II", seconds, 1024))
    stbl = mp4_box(b"stbl", stts)
    minf = mp4_box(b"minf", stbl)
    mdia = mp4_box(b"mdia", mdhd + minf)
    trak = mp4_box(b"trak", mdia)
    moov = mp4_box(b"moov", trak)
    return ftyp + moov


def test_mp4_duration_fallback_uses_sample_timing_when_header_duration_is_zero():
    data = mp4_with_zero_header_and_stts(3)
    assert _mp4_duration_seconds(data) == pytest.approx(3.0)


def test_m4a_parser_zero_duration_is_recovered_from_sample_table(monkeypatch):
    import mutagen
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_args, **_kwargs: SimpleNamespace(
            info=SimpleNamespace(length=0.0),
            mime=["audio/mp4"],
        ),
    )
    duration_ms, mime, filename = measure_audio(mp4_with_zero_header_and_stts(4), "recording.m4a", "audio/mp4")
    assert duration_ms == 4000
    assert mime == "audio/mp4"
    assert filename == "recording.m4a"

def test_duration_is_measured_from_audio_payload():
    content, filename, mime, duration_ms = asyncio.run(
        read_validated_audio_upload(upload(wav_bytes(2.25)), max_bytes=1024 * 1024)
    )
    assert content
    assert filename == "recording.wav"
    assert mime == "audio/wav"
    assert duration_ms == 2250


def test_wav_duration_fallback_recovers_when_metadata_parser_reports_zero(monkeypatch):
    import mutagen

    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_args, **_kwargs: SimpleNamespace(
            info=SimpleNamespace(length=0.0),
            mime=["audio/wav"],
        ),
    )
    duration_ms, mime, filename = measure_audio(wav_bytes(2.75), "recording.wav")
    assert duration_ms == 2750
    assert mime == "audio/wav"
    assert filename == "recording.wav"


def test_wav_duration_is_derived_from_data_chunk_and_byte_rate():
    assert _wav_duration_seconds(wav_bytes(1.5)) == pytest.approx(1.5)



def test_unfinalized_wav_zero_data_size_uses_uploaded_audio_bytes():
    data = bytearray(wav_bytes(1.25))
    # Simulate a recorder that wrote audio frames but did not patch the
    # RIFF/data chunk sizes before upload.
    data[4:8] = (36).to_bytes(4, "little")
    data[40:44] = (0).to_bytes(4, "little")
    assert _wav_duration_seconds(bytes(data)) == pytest.approx(1.25)

def test_truncated_wav_data_chunk_is_not_treated_as_valid_audio():
    data = wav_bytes(1.0)[:-20]
    assert _wav_duration_seconds(data) is None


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
