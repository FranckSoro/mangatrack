"""Registry of MangaTrack scan source connectors."""
from __future__ import annotations

from typing import Dict, List, Optional
from urllib.parse import urlparse

from .aniverse import AniverseSource
from .asurascans import AsuraScansSource
from .base import BaseScanSource, SourceChapterInfo, SourceSeriesDetail, SourceSeriesSummary

_SOURCES: Dict[str, BaseScanSource] = {
    AniverseSource.key: AniverseSource(),
    AsuraScansSource.key: AsuraScansSource(),
}


def list_sources() -> List[BaseScanSource]:
    return sorted(_SOURCES.values(), key=lambda s: (s.priority, s.key))


def get_source(source_key: str) -> Optional[BaseScanSource]:
    return _SOURCES.get((source_key or "").strip().lower())


def find_source_for_url(url: str) -> Optional[BaseScanSource]:
    for source in list_sources():
        if source.matches_url(url):
            return source
    return None


def is_allowed_proxy_image_url(url: str) -> bool:
    """Restrict `/api/sources/proxy-image` strictly to verified scan CDN hosts (never an open proxy)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for source in _SOURCES.values():
        if any(host == h or host.endswith(f".{h}") for h in source.allowed_image_hosts):
            return True
    return False


__all__ = [
    "AniverseSource",
    "AsuraScansSource",
    "BaseScanSource",
    "SourceChapterInfo",
    "SourceSeriesDetail",
    "SourceSeriesSummary",
    "find_source_for_url",
    "get_source",
    "is_allowed_proxy_image_url",
    "list_sources",
]
