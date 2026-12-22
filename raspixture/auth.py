"""Password hashing and signed session cookie helpers for RasPixture Admin UI."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

DEFAULT_ADMIN_PASSWORD = "raspixture"
SESSION_COOKIE_NAME = "raspixture_session"
SESSION_TTL_SECONDS = 5 * 60  # 5-minute inactivity timeout
PBKDF2_ITERATIONS = 100_000


def hash_password(password: str, salt: bytes | None = None) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256."""
    if not password:
        raise ValueError("Password cannot be empty.")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash."""
    try:
        scheme, salt_hex, digest_hex = stored_hash.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False

    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return hmac.compare_digest(actual, expected)


def create_session_token(secret: str, ttl_seconds: int = SESSION_TTL_SECONDS, now: int | None = None) -> str:
    """Create an HMAC-signed session token containing its expiration timestamp."""
    exp = int((now if now is not None else time.time()) + ttl_seconds)
    nonce = secrets.token_hex(8)
    payload = f"{exp}.{nonce}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: str | None, secret: str, now: int | None = None) -> bool:
    """Validate signature and expiration of a session token."""
    if not token or not secret:
        return False
    parts = token.split(".", 2)
    if len(parts) != 3:
        return False
    exp_str, nonce, sig = parts
    if not exp_str.isdigit():
        return False
    payload = f"{exp_str}.{nonce}"
    expected_sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False
    current = now if now is not None else time.time()
    return int(exp_str) > current
