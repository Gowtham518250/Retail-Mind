"""Shared server-side media validation for inbound voice recordings."""
from __future__ import annotations

import io
import logging
import math
import struct
from pathlib import Path
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger(__name__)

MAX_VOICE_AUDIO_DURATION_MS = 30_000
ALLOWED_AUDIO_SUFFIXES = {".wav", ".m4a", ".aac", ".mp3", ".mpeg", ".mpga", ".mp4", ".ogg", ".opus", ".webm", ".flac"}
MIME_SUFFIX = {
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/vnd.wave": ".wav",
    "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg", "audio/flac": ".flac", "audio/webm": ".webm",
}


def _wav_duration_seconds(data: bytes) -> float | None:
    """Measure RIFF/WAVE duration from its actual data chunk and byte rate.

    Mutagen normally supplies this value, but some recorder-produced WAV files
    expose a zero/unknown stream length even though their finalized data chunk
    contains audio. This bounded parser is a WAV-only fallback; it does not
    trust the multipart duration field or the filename.
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None

    offset = 12
    byte_rate = None
    data_bytes = 0
    saw_data = False

    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        chunk_start = offset + 8
        chunk_end = chunk_start + chunk_size
        if chunk_id == b"data" and chunk_size == 0 and chunk_start < len(data):
            # Some recorders upload a WAV whose RIFF/data sizes were never
            # finalized. If the data chunk is last, use the actual bounded
            # bytes remaining in the uploaded file rather than treating it
            # as a zero-length recording.
            saw_data = True
            data_bytes += len(data) - chunk_start
            break
        if chunk_end > len(data):
            return None

        if chunk_id == b"fmt " and chunk_size >= 16:
            byte_rate = struct.unpack_from("<I", data, chunk_start + 8)[0]
        elif chunk_id == b"data":
            saw_data = True
            data_bytes += chunk_size

        offset = chunk_end + (chunk_size & 1)

    if not saw_data or not byte_rate or data_bytes <= 0:
        return None
    seconds = data_bytes / float(byte_rate)
    return seconds if math.isfinite(seconds) and seconds > 0 else None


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


def _mp4_boxes(data: bytes, start: int, end: int):
    """Iterate bounded ISO-BMFF boxes, including extended and to-end sizes."""
    pos = start
    while pos + 8 <= end:
        size = struct.unpack_from(">I", data, pos)[0]
        kind = data[pos + 4:pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos + header, pos + size
        pos += size


def _mp4_duration_seconds(data: bytes) -> float | None:
    """Recover duration from MP4 media headers/sample tables when header length is zero."""
    if len(data) < 16 or data[4:8] != b"ftyp":
        return None
    containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"moof", b"traf", b"mvex"}
    durations: list[float] = []

    def walk(start: int, end: int, depth: int = 0, media_scale: int = 0):
        if depth > 12:
            return
        for kind, pstart, pend in _mp4_boxes(data, start, end):
            payload = data[pstart:pend]
            if kind in containers:
                walk(pstart, pend, depth + 1, media_scale)
            elif kind == b"mdhd":
                if not payload:
                    continue
                version = payload[0]
                if version == 1 and len(payload) >= 32:
                    scale = struct.unpack_from(">I", payload, 20)[0]
                    ticks = struct.unpack_from(">Q", payload, 24)[0]
                elif version == 0 and len(payload) >= 20:
                    scale = struct.unpack_from(">I", payload, 12)[0]
                    ticks = struct.unpack_from(">I", payload, 16)[0]
                else:
                    continue
                if scale > 0:
                    media_scale = scale
                    if ticks > 0:
                        durations.append(ticks / float(scale))
            elif kind == b"stts" and len(payload) >= 8 and media_scale > 0:
                count = struct.unpack_from(">I", payload, 4)[0]
                if count > 100_000 or 8 + count * 8 > len(payload):
                    continue
                ticks = 0
                for index in range(count):
                    samples, delta = struct.unpack_from(">II", payload, 8 + index * 8)
                    ticks += samples * delta
                if ticks > 0:
                    durations.append(ticks / float(media_scale))

    try:
        walk(0, len(data))
    except (ValueError, struct.error, OverflowError):
        return None
    valid = [value for value in durations if math.isfinite(value) and value > 0]
    return max(valid) if valid else None

def measure_audio(payload: bytes, filename: str, declared_content_type: str | None = None) -> tuple[int, str, str]:
    suffix = Path(filename).suffix.lower()
    declared_mime = (declared_content_type or "unknown").split(";", 1)[0].strip().lower()
    if suffix and suffix not in ALLOWED_AUDIO_SUFFIXES:
        raise HTTPException(status_code=415, detail="Upload a supported audio recording.")

    parsed = None
    parser_error = None
    try:
        from mutagen import File as MutagenFile
        parsed = MutagenFile(io.BytesIO(payload), easy=False)
    except Exception as exc:
        parser_error = type(exc).__name__

    seconds, mime = None, None
    parser_name = type(parsed).__name__ if parsed is not None else "unrecognized"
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
        mime = "audio/webm"

    # Prefer the byte-derived WAV measurement when the metadata parser reports
    # zero or no duration. This specifically fixes finalized WAV uploads whose
    # parser metadata is incomplete while preserving the strict upper bound.
    if payload.startswith(b"RIFF") and payload[8:12] == b"WAVE":
        wav_seconds = _wav_duration_seconds(payload)
        if wav_seconds is not None and (seconds is None or seconds <= 0):
            seconds, mime = wav_seconds, "audio/wav"

    # Mutagen may recognize a container but still return no usable duration.
    # In that case, try the existing WebM container-duration fallback too.
    if payload.startswith(b"\x1a\x45\xdf\xa3"):
        webm_seconds = _webm_duration(payload)
        if webm_seconds is not None and (seconds is None or seconds <= 0):
            seconds, mime = webm_seconds, "audio/webm"

    # Some Android M4A/MP4 recorders leave container duration fields at zero
    # while writing valid AAC sample timing into the stts table.
    if payload[4:8] == b"ftyp" and (seconds is None or seconds <= 0):
        mp4_seconds = _mp4_duration_seconds(payload)
        if mp4_seconds is not None:
            seconds, mime = mp4_seconds, "audio/mp4"
    if seconds is None or not math.isfinite(seconds):
        logger.warning(
            "VOICE_AUDIO_REJECT reason=duration_unverified bytes=%d suffix=%s declared_mime=%s parser=%s parser_error=%s",
            len(payload), suffix or "none", declared_mime, parser_name, parser_error or "none",
        )
        raise HTTPException(status_code=422, detail="The audio duration could not be verified from the recording. Please record again.")
    if seconds <= 0:
        logger.warning(
            "VOICE_AUDIO_REJECT reason=nonpositive_duration bytes=%d suffix=%s declared_mime=%s parser=%s detected_mime=%s",
            len(payload), suffix or "none", declared_mime, parser_name, mime or "unknown",
        )
        raise HTTPException(status_code=422, detail="Audio duration must be greater than zero.")
    duration_ms = int(round(seconds * 1000))
    if duration_ms > MAX_VOICE_AUDIO_DURATION_MS:
        logger.warning(
            "VOICE_AUDIO_REJECT reason=duration_limit duration_ms=%d bytes=%d suffix=%s declared_mime=%s parser=%s",
            duration_ms, len(payload), suffix or "none", declared_mime, parser_name,
        )
        raise HTTPException(status_code=422, detail="This voice recording is longer than 30 seconds. Please record a shorter phrase.")

    if mime == "audio/webm":
        detected_suffix = ".webm"
    else:
        detected_suffix = MIME_SUFFIX.get(mime or "")
    if not detected_suffix:
        raise HTTPException(status_code=415, detail="This audio format is not supported.")

    safe_name = Path(filename or "voice-audio").name
    # Keep the extension aligned with the detected container, not a misleading
    # extension supplied by the client.
    if Path(safe_name).suffix.lower() != detected_suffix:
        safe_name = str(Path(safe_name).with_suffix(detected_suffix))
    logger.info(
        "VOICE_AUDIO_VALIDATED duration_ms=%d bytes=%d suffix=%s declared_mime=%s detected_mime=%s parser=%s",
        duration_ms, len(payload), suffix or "none",
        declared_mime, mime, parser_name,
    )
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
    duration_ms, mime, safe_name = measure_audio(
        content, filename, getattr(upload, "content_type", None)
    )
    return content, safe_name, mime, duration_ms
