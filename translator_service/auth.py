"""
Authentication and CORS helpers for the MangaTrack translator microservice.

Supports both:
- Server-to-server requests from Django (`X-Translator-Token` or `Authorization: Bearer ...`)
- Direct browser-to-worker requests (`TRANSLATOR_PUBLIC_URL`) using short-lived HMAC-SHA256 tokens
  (`<expires_unix>.<subject>.<signature_hex>`) signed by Django so `TRANSLATOR_API_SECRET` is never
  exposed to browsers.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from typing import List, Optional

logger = logging.getLogger(__name__)


def get_worker_secret() -> str:
    return (os.getenv("TRANSLATOR_API_SECRET") or "").strip()


def is_auth_required() -> bool:
    raw = (os.getenv("TRANSLATOR_REQUIRE_AUTH") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    return bool(get_worker_secret())


def build_worker_auth_token(secret: str, subject: str = "server", ttl_seconds: int = 21600, now: Optional[float] = None) -> str:
    """Create a stateless HMAC-SHA256 token `<exp>.<subject>.<hex_digest>`."""
    clean_secret = (secret or "").strip()
    if not clean_secret:
        return ""
    safe_subject = "".join(ch for ch in str(subject or "user") if ch.isalnum() or ch in ("-", "_")) or "user"
    exp = int((now if now is not None else time.time()) + max(1, int(ttl_seconds)))
    payload = f"{exp}.{safe_subject}"
    sig = hmac.new(clean_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_worker_auth_token(token: Optional[str], secret: Optional[str] = None, now: Optional[float] = None) -> bool:
    """
    Verify either a signed HMAC token `<exp>.<subject>.<sig>` or a direct shared-secret match.
    If no secret is configured and `TRANSLATOR_REQUIRE_AUTH` is not enabled, local dev requests are allowed.
    """
    effective_secret = (get_worker_secret() if secret is None else secret or "").strip()
    if not effective_secret:
        return not is_auth_required()

    candidate = (token or "").strip()
    if not candidate:
        return False

    secret_bytes = effective_secret.encode("utf-8")

    # 1. Signed ephemeral token `<exp>.<subject>.<sig>`
    parts = candidate.split(".")
    if len(parts) == 3:
        exp_str, subject, provided_sig = parts
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        current_ts = time.time() if now is None else now
        if exp < int(current_ts):
            return False
        payload = f"{exp_str}.{subject}"
        expected_sig = hmac.new(secret_bytes, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(provided_sig.lower(), expected_sig.lower())

    # 2. Direct shared secret (server-to-server or admin health CLI)
    return hmac.compare_digest(candidate.encode("utf-8"), secret_bytes)


def extract_request_token(headers) -> str:
    """Extract token from `X-Translator-Token` or `Authorization: Bearer <token>`."""
    direct = (headers.get("x-translator-token") or "").strip()
    if direct:
        return direct
    auth_header = (headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


def get_cors_allowed_origins() -> List[str]:
    """Return allowed CORS origins (never defaults to `*` unless explicitly requested)."""
    raw = (os.getenv("CORS_ALLOWED_ORIGINS") or "").strip()
    if raw:
        origins = [item.strip().rstrip("/") if item.strip() != "*" else "*" for item in raw.split(",") if item.strip()]
        if origins:
            return origins

    defaults = [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "https://mangatrackk.vercel.app",
    ]
    site_url = (os.getenv("SITE_URL") or "").strip().rstrip("/")
    if site_url and site_url not in defaults:
        defaults.append(site_url)
    return defaults
