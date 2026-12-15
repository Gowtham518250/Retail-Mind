"""Keyed, domain-separated hashing for short-lived OTP and reset proofs."""
import hashlib
import hmac
import os


def otp_fingerprint(value: str, *, purpose: str) -> str:
    """Hash a verification code with a server-held pepper.

    Six-digit OTPs have a tiny search space; an unkeyed digest lets anyone with
    a database dump test every possible code offline. HMAC prevents that unless
    the separate server secret is also compromised.
    """
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError("A non-empty OTP or reset proof is required.")
    normalized_purpose = str(purpose or "").strip().lower()
    if not normalized_purpose:
        raise ValueError("A hash purpose is required.")

    key = (os.getenv("OTP_HASH_SECRET") or os.getenv("SECRET_KEY") or "").strip()
    if len(key.encode("utf-8")) < 32:
        raise RuntimeError(
            "OTP_HASH_SECRET or SECRET_KEY must contain at least 32 characters."
        )
    message = f"retail-mind:otp:v1:{normalized_purpose}:{normalized}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def otp_fingerprint_matches(
    stored_fingerprint: str,
    supplied_value: str,
    *,
    purpose: str,
) -> bool:
    """Compare a supplied proof in constant time."""
    try:
        candidate = otp_fingerprint(supplied_value, purpose=purpose)
    except (RuntimeError, ValueError):
        return False
    return hmac.compare_digest(str(stored_fingerprint or ""), candidate)
