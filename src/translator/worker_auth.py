"""
Stateless HMAC-SHA256 token generator for authenticating Django and browser requests
against `translator_service` without exposing `TRANSLATOR_API_SECRET` to clients.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from typing import Dict

from django.conf import settings


def get_translator_secret() -> str:
    return (
        os.getenv("TRANSLATOR_API_SECRET")
        or getattr(settings, "TRANSLATOR_API_SECRET", "")
        or ""
    ).strip()


def build_translator_token(subject: str = "server", ttl_seconds: int = 21600) -> str:
    """Generate `<expires_unix>.<subject>.<hmac_sha256_hex>` when `TRANSLATOR_API_SECRET` is configured."""
    secret = get_translator_secret()
    if not secret:
        return ""
    safe_subject = "".join(ch for ch in str(subject or "user") if ch.isalnum() or ch in ("-", "_")) or "user"
    exp = int(time.time() + max(60, int(ttl_seconds)))
    payload = f"{exp}.{safe_subject}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def build_worker_headers(subject: str = "server", ttl_seconds: int = 600) -> Dict[str, str]:
    """Return authentication headers for Django -> translator_service HTTP calls."""
    token = build_translator_token(subject=subject, ttl_seconds=ttl_seconds)
    if not token:
        return {}
    return {"X-Translator-Token": token}
