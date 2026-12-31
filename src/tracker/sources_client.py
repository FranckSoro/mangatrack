"""
HTTP client for Django (`tracker`) to talk to `translator_service`'s `/api/sources/*` endpoints
using ephemeral HMAC-SHA256 tokens and a Keep-Alive connection pool.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import threading
from typing import Any, Dict, List, Optional

import httpx
from django.conf import settings

from translator.worker_auth import build_worker_headers


class SourceWorkerError(Exception):
    """Raised when `translator_service` returns an error or is unreachable."""

    def __init__(self, message: str, *, status_code: int = 502, blocked: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.blocked = blocked


_REAL_HTTPX_CLIENT = httpx.Client
_POOL_LOCK = threading.Lock()
_SHARED_CLIENT: Optional[httpx.Client] = None


def _worker_url(path: str) -> str:
    base = (
        os.getenv('TRANSLATOR_SERVICE_URL')
        or getattr(settings, 'TRANSLATOR_SERVICE_URL', 'http://127.0.0.1:8001')
    ).rstrip('/')
    return f"{base}{path}"


def _timeout(read_timeout: float = 35.0) -> httpx.Timeout:
    return httpx.Timeout(connect=10.0, read=read_timeout, write=15.0, pool=10.0)


@contextmanager
def _borrow_client(timeout: httpx.Timeout):
    global _SHARED_CLIENT
    if httpx.Client is not _REAL_HTTPX_CLIENT:
        with httpx.Client(timeout=timeout) as mocked:
            yield mocked
        return
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        with _POOL_LOCK:
            if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
                _SHARED_CLIENT = _REAL_HTTPX_CLIENT(
                    timeout=timeout,
                    limits=httpx.Limits(max_keepalive_connections=12, max_connections=24, keepalive_expiry=60.0),
                )
    yield _SHARED_CLIENT


def _request_json(
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json_payload: Optional[Dict[str, Any]] = None,
    subject: str = 'server',
    read_timeout: float = 35.0,
) -> Dict[str, Any]:
    headers = build_worker_headers(subject=subject)
    timeout = _timeout(read_timeout=read_timeout)
    url = _worker_url(path)

    try:
        with _borrow_client(timeout) as client:
            if method == 'GET':
                resp = client.get(url, params=params, headers=headers, timeout=timeout)
            else:
                resp = client.post(url, json=json_payload, headers=headers, timeout=timeout)
    except httpx.ConnectError as exc:
        raise SourceWorkerError('Le service de sources (worker) est hors ligne.', status_code=503) from exc
    except httpx.TimeoutException as exc:
        raise SourceWorkerError('Délai dépassé lors de la récupération de la source.', status_code=504) from exc
    except httpx.HTTPError as exc:
        raise SourceWorkerError(f'Erreur réseau vers le service de sources : {exc}', status_code=502) from exc

    if resp.status_code >= 400:
        detail = {}
        try:
            detail = resp.json().get('detail', {})
        except Exception:
            pass
        msg = detail.get('message') if isinstance(detail, dict) else str(detail or f'Erreur HTTP {resp.status_code}')
        blocked = bool(detail.get('blocked')) if isinstance(detail, dict) else False
        raise SourceWorkerError(msg, status_code=resp.status_code, blocked=blocked)

    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError as exc:
        raise SourceWorkerError('Réponse JSON invalide du service de sources.', status_code=502) from exc


def list_worker_sources(*, subject: str = 'server') -> List[Dict[str, Any]]:
    data = _request_json('GET', '/api/sources', subject=subject, read_timeout=15.0)
    return data.get('sources') or []


def fetch_source_latest(
    source_key: str,
    *,
    page: int = 1,
    page_size: int = 24,
    subject: str = 'server',
) -> List[Dict[str, Any]]:
    data = _request_json(
        'GET',
        f'/api/sources/{source_key}/latest',
        params={'page': page, 'page_size': page_size},
        subject=subject,
    )
    return data.get('items') or []


def search_source(
    source_key: str,
    query: str,
    *,
    page: int = 1,
    page_size: int = 24,
    subject: str = 'server',
) -> List[Dict[str, Any]]:
    data = _request_json(
        'GET',
        f'/api/sources/{source_key}/search',
        params={'q': query, 'page': page, 'page_size': page_size},
        subject=subject,
    )
    return data.get('items') or []


def resolve_known_anilist(
    source_key: str,
    anilist_ids: List[int],
    *,
    subject: str = 'server',
) -> Dict[int, Dict[str, Any]]:
    if not anilist_ids:
        return {}
    data = _request_json(
        'POST',
        f'/api/sources/{source_key}/known-anilist',
        json_payload={'anilist_ids': [int(x) for x in anilist_ids if int(x) > 0]},
        subject=subject,
    )
    raw = data.get('items') or {}
    out: Dict[int, Dict[str, Any]] = {}
    for k, v in raw.items():
        try:
            out[int(k)] = v
        except (TypeError, ValueError):
            continue
    return out


def fetch_source_chapters(
    source_key: str,
    *,
    series_url: str = '',
    source_series_id: str = '',
    subject: str = 'server',
) -> Dict[str, Any]:
    data = _request_json(
        'POST',
        f'/api/sources/{source_key}/chapters',
        json_payload={
            'series_url': series_url,
            'source_series_id': source_series_id,
        },
        subject=subject,
        read_timeout=45.0,
    )
    return data.get('series') or {}


def fetch_source_pages(
    source_key: str,
    chapter_url: str,
    *,
    subject: str = 'server',
) -> Dict[str, Any]:
    return _request_json(
        'POST',
        f'/api/sources/{source_key}/pages',
        json_payload={'chapter_url': chapter_url},
        subject=subject,
        read_timeout=45.0,
    )
