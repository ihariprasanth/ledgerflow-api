"""Password hashing (PBKDF2-HMAC-SHA256) and minimal HMAC-SHA256 signed JWT tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    actual_salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), actual_salt.encode("utf-8"), 120_000)
    return actual_salt, dk.hex()


def verify_password(password: str, salt: str, expected_hex: str) -> bool:
    _, candidate = hash_password(password, salt=salt)
    return hmac.compare_digest(candidate, expected_hex)


def _secret() -> bytes:
    return os.getenv("JWT_SECRET", "dev-only-secret-change-in-env").encode("utf-8")


def create_access_token(user_id: int, username: str) -> str:
    ttl_min = int(os.getenv("JWT_EXPIRE_MINUTES", "120"))
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(
        json.dumps({"sub": str(user_id), "username": username, "iat": now, "exp": now + ttl_min * 60}, separators=(",", ":")).encode("utf-8")
    )
    sig = _b64url(hmac.new(_secret(), f"{header}.{payload}".encode("ascii"), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def decode_access_token(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Malformed token")
    header, payload, sig = parts
    expected = _b64url(hmac.new(_secret(), f"{header}.{payload}".encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise ValueError("Invalid token signature")
    data = json.loads(_b64url_decode(payload).decode("utf-8"))
    if int(data.get("exp", 0)) < int(time.time()):
        raise ValueError("Token expired")
    return data
