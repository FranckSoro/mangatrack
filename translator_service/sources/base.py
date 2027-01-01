"""
Base contract, standardized DTOs, polite domain rate-limiter, and ephemeral TTL metadata cache
for MangaTrack scan source connectors (zero permanent image storage, SSRF-safe HTTP only).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

from translator_service.extractor import (
    DEFAULT_HEADERS,
    ExtractedChapter,
    ExtractionError,
    _create_safe_http_client,
    _safe_get,
    is_antibot_blocked_response,
    validate_public_url,
)


def normalize_chapter_number(raw: Any) -> Optional[str]:
    """Normalize chapter values (12, 12.0, '12.50', 'Chapter 12.5') to a canonical decimal string."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if not match:
        return None
    try:
        dec = Decimal(match.group(1)).normalize()
        formatted = format(dec, "f")
        if "." in formatted:
            formatted = formatted.rstrip("0").rstrip(".")
        return formatted or "0"
    except (InvalidOperation, ValueError):
        return None


def chapter_sort_key(chapter_number: str) -> Decimal:
    try:
        return Decimal(str(chapter_number))
    except (InvalidOperation, ValueError):
        return Decimal("-1")


def parse_iso_datetime(raw: Any) -> Optional[str]:
    """Return a clean ISO-8601 UTC timestamp string, ignoring Go zero-dates (0001-01-01)."""
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or val.startswith("0001-01-01"):
        return None
    try:
        normalized = val.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        if dt.year < 1990:
            return None
        return dt.isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


def is_future_iso_datetime(iso_str: Optional[str], *, now: Optional[datetime] = None) -> bool:
    if not iso_str:
        return False
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        return dt > ref
    except ValueError:
        return False


def normalize_series_type(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("manhwa", "webtoon", "long strip"):
        return "manhwa"
    if val in ("manhua",):
        return "manhua"
    if val in ("novel", "light novel", "web novel"):
        return "novel"
    return "manga"


@dataclass
class SourceChapterInfo:
    chapter_number: str
    chapter_url: str
    source_chapter_id: str = ""
    title: str = ""
    published_at: Optional[str] = None
    is_locked: bool = False
    unlock_at: Optional[str] = None
    preview_image_url: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SourceSeriesSummary:
    source_key: str
    source_series_id: str
    slug: str
    base_slug: str
    title: str
    series_url: str
    cover_url: str = ""
    series_type: str = "manga"
    status: str = ""
    alt_titles: List[str] = field(default_factory=list)
    anilist_id: Optional[int] = None
    mal_id: Optional[int] = None
    latest_chapters: List[SourceChapterInfo] = field(default_factory=list)
    latest_chapter_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["latest_chapters"] = [ch.to_dict() for ch in self.latest_chapters]
        return data


@dataclass
class SourceSeriesDetail(SourceSeriesSummary):
    description: str = ""
    author: str = ""
    genres: List[str] = field(default_factory=list)
    chapters: List[SourceChapterInfo] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = super().to_dict()
        data["chapters"] = [ch.to_dict() for ch in self.chapters]
        return data


class DomainRateLimiter:
    """Thread-safe polite per-domain rate limiter to prevent request bursts against scan sites."""

    def __init__(self, min_interval_seconds: float = 1.2):
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._lock = threading.Lock()
        self._last_request_at: Dict[str, float] = {}

    def wait(self, domain: str) -> None:
        if self.min_interval_seconds <= 0:
            return
        key = (domain or "").lower()
        while True:
            with self._lock:
                now = time.monotonic()
                last = self._last_request_at.get(key, 0.0)
                remaining = (last + self.min_interval_seconds) - now
                if remaining <= 0:
                    self._last_request_at[key] = now
                    return
            time.sleep(min(remaining, 0.5))


class EphemeralMetadataCache:
    """Small in-memory TTL+LRU cache for JSON/HTML metadata responses (never stores images)."""

    def __init__(self, max_items: int = 128):
        self.max_items = max(1, int(max_items))
        self._lock = threading.Lock()
        self._store: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()

    def get(self, key: str) -> Any:
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            expires_at, value = entry
            if time.monotonic() > expires_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return value

    def set(self, key: str, value: Any, ttl_seconds: float = 120.0) -> None:
        if ttl_seconds <= 0:
            return
        with self._lock:
            self._store[key] = (time.monotonic() + ttl_seconds, value)
            self._store.move_to_end(key)
            while len(self._store) > self.max_items:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_GLOBAL_RATE_LIMITER = DomainRateLimiter(min_interval_seconds=1.25)
_GLOBAL_META_CACHE = EphemeralMetadataCache(max_items=160)


class BaseScanSource(ABC):
    """Abstract contract implemented by every MangaTrack scan source connector."""

    key: str = ""
    name: str = ""
    language: str = "en"
    base_url: str = ""
    priority: int = 50
    allowed_hosts: Tuple[str, ...] = ()
    allowed_image_hosts: Tuple[str, ...] = ()

    def __init__(
        self,
        *,
        rate_limiter: Optional[DomainRateLimiter] = None,
        cache: Optional[EphemeralMetadataCache] = None,
    ):
        self.rate_limiter = rate_limiter or _GLOBAL_RATE_LIMITER
        self.cache = cache or _GLOBAL_META_CACHE

    def metadata(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "language": self.language,
            "base_url": self.base_url,
            "priority": self.priority,
            "supports_anilist_lookup": False,
        }

    def matches_url(self, url: str) -> bool:
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        return any(host == h or host.endswith(f".{h}") for h in self.allowed_hosts)

    def is_chapter_url(self, url: str) -> bool:
        return self.matches_url(url)

    def _http_get(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        accept: Optional[str] = None,
        referer: Optional[str] = None,
        timeout: float = 22.0,
        allow_404: bool = False,
    ) -> httpx.Response:
        clean_url = validate_public_url(url)
        host = (urlparse(clean_url).hostname or "").lower()
        self.rate_limiter.wait(host)

        headers = dict(DEFAULT_HEADERS)
        if accept:
            headers["Accept"] = accept
        if referer:
            headers["Referer"] = referer

        try:
            with _create_safe_http_client(timeout=timeout, headers=headers) as client:
                resp = _safe_get(client, clean_url, params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ExtractionError(f"Erreur réseau sur {self.name} : {exc}") from exc

        if allow_404 and resp.status_code == 404:
            return resp

        if is_antibot_blocked_response(resp.status_code, resp.text, check_limit=8000):
            title_m = re.search(r"<title[^>]*>(.*?)</title>", (resp.text or "")[:4000], re.IGNORECASE | re.DOTALL)
            page_title = re.sub(r"\s+", " ", title_m.group(1)).strip()[:120] if title_m else ""
            logger.warning(
                "Source '%s' blocked request (%s): status=%s server=%r cf-mitigated=%r cf-ray=%r title=%r",
                self.key,
                clean_url,
                resp.status_code,
                resp.headers.get("server", ""),
                resp.headers.get("cf-mitigated", ""),
                resp.headers.get("cf-ray", ""),
                page_title,
            )
            raise ExtractionError(
                "La source a temporairement refusé la requête (protection anti-bot ou limitation).",
                blocked=True,
            )

        if resp.status_code >= 400:
            logger.warning("Source '%s' HTTP error (%s): status=%s", self.key, clean_url, resp.status_code)
            raise ExtractionError(f"La source a répondu avec HTTP {resp.status_code}.")

        return resp

    @abstractmethod
    def get_latest_updates(self, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        raise NotImplementedError

    @abstractmethod
    def search(self, query: str, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        raise NotImplementedError

    @abstractmethod
    def get_series_chapters(self, series_url: str, source_series_id: str = "") -> SourceSeriesDetail:
        raise NotImplementedError

    @abstractmethod
    def get_chapter_pages(self, chapter_url: str) -> ExtractedChapter:
        raise NotImplementedError

    def resolve_known_anilist_ids(self, anilist_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        return {}
