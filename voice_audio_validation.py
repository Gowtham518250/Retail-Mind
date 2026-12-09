"""Shared server-side media validation for inbound voice recordings."""
from __future__ import annotations

import io
import math
import struct
from pathlib import Path
from typing import Any

from fastapi import HTTPException

MAX_VOICE_AUDIO_DURATION_MS = 30_000
ALLOWED_AUDIO_SUFFIXES = {".wav", ".m4a", ".aac", ".mp3", ".mpeg", ".mpga", ".mp4", ".ogg", ".opus", ".webm", ".flac"}
MIME_SUFFIX = {
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/vnd.wave": ".wav",
    "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg", "audio/flac": ".flac",
}


def _vint(data: bytes, offset: int, identifier: bool = False):
    if offset >= len(data):
        raise ValueError("truncated EBML")
    marker, width = 0x80, 1
    while width <= 8 and not data[offset] & marker:
        marker >>= 1
        width += 1
    if width > 8 or offset + width > len(data):
        raise ValueError("invalid EBML")
    raw = int.from_bytes(data[offset:offset + width], "big")
    if identifier:
        return width, raw
    value = raw & ((1 << (7 * width)) - 1)
    return width, None if value == (1 << (7 * width)) - 1 else value


def _elements(data: bytes, start: int, end: int):
    pos = start
    while pos < end:
        id_width, element_id = _vint(data, pos, True)
        size_width, size = _vint(data, pos + id_width)
        value_start = pos + id_width + size_width
        value_end = end if size is None else value_start + size
        if value_end > end or value_end <= pos:
            raise ValueError("invalid EBML element")
        yield element_id, value_start, value_end
        if size is None:
            return
        pos = value_end


def _webm_duration(data: bytes) -> float | None:
    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return None
    for eid, start, end in _elements(data, 0, len(data)):
        if eid != 0x18538067:
            continue
        for child, info_start, info_end in _elements(data, start, end):
            if child != 0x1549A966:
                continue
            scale, duration = 1_000_000, None
            for info_id, value_start, value_end in _elements(data, info_start, info_end):
                raw = data[value_start:value_end]
                if info_id == 0x2AD7B1 and 1 <= len(raw) <= 8:
                    scale = int.from_bytes(raw, "big")
                elif info_id == 0x4489 and len(raw) in (4, 8):
                    duration = struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0]
            return duration * scale / 1_000_000_000 if duration is not None else None
    return None


def measure_audio(payload: bytes, filename: str) -> tuple[int, str, str]:
    suffix = Path(filename).suffix.lower()
    if suffix and suffix not in ALLOWED_AUDIO_SUFFIXES:
        raise HTTPException(status_code=415, detail="Upload a supported audio recording.")
    parsed = None
    try:
        from mutagen import File as MutagenFile
        parsed = MutagenFile(io.BytesIO(payload), easy=False)
    except Exception:
        parsed = None

    seconds, mime = None, None
    if parsed is not None:
        try:
            seconds = float(parsed.info.length)
        except (AttributeError, TypeError, ValueError, OverflowError):
            pass
        mime_values = getattr(parsed, "mime", None) or []
        mime = next((str(v).lower() for v in mime_values if str(v).lower().startswith("audio/")), None)
        if mime in {"audio/x-wav", "audio/vnd.wave"}:
            mime = "audio/wav"
        class_name = type(parsed).__name__.lower()
        if not mime:
            if "wave" in class_name or "aiff" in class_name:
                mime = "audio/wav"
            elif "mp3" in class_name or "mpeg" in class_name:
                mime = "audio/mpeg"
            elif "mp4" in class_name or "m4a" in class_name:
                mime = "audio/mp4"
            elif "flac" in class_name:
                mime = "audio/flac"
            elif "ogg" in class_name or "opus" in class_name:
                mime = "audio/ogg"
            elif "aac" in class_name:
                mime = "audio/aac"
    elif payload.startswith(b"\x1a\x45\xdf\xa3"):
        seconds, mime = _webm_duration(payload), "audio/webm"

    if seconds is None or not math.isfinite(seconds):
        raise HTTPException(status_code=422, detail="The audio duration could not be verified from the recording. Please record again.")
    if seconds <= 0:
        raise HTTPException(status_code=422, detail="Audio duration must be greater than zero.")
    duration_ms = int(round(seconds * 1000))
    if duration_ms > MAX_VOICE_AUDIO_DURATION_MS:
        raise HTTPException(status_code=422, detail="This voice recording is longer than 30 seconds. Please record a shorter phrase.")
    if mime == "audio/webm":
        detected_suffix = ".webm"
    else:
        detected_suffix = MIME_SUFFIX.get(mime or "")
    if not detected_suffix:
        raise HTTPException(status_code=415, detail="This audio format is not supported.")
    safe_name = Path(filename or "voice-audio").name
    if not Path(safe_name).suffix:
        safe_name += detected_suffix
    return duration_ms, mime, safe_name


async def read_validated_audio_upload(upload: Any, *, max_bytes: int, default_filename: str = "voice-audio.wav"):
    """Read the bounded upload once and trust only the duration parsed from media bytes."""
    filename = Path(getattr(upload, "filename", None) or default_filename).name
    content = await upload.read(int(max_bytes) + 1)
    if not content:
        raise HTTPException(status_code=422, detail="The audio recording is empty.")
    if len(content) > int(max_bytes):
        limit_mb = max(1, int(max_bytes / (1024 * 1024)))
        raise HTTPException(status_code=413, detail=f"The audio recording exceeds the {limit_mb} MB limit.")
    duration_ms, mime, safe_name = measure_audio(content, filename)
    return content, safe_name, mime, duration_ms
