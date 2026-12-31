"""
Client léger et gratuit pour l'API publique AniList GraphQL (0 €, aucune clé API).
Inclut un cache Django (10 min), le tri par pertinence SEARCH_MATCH et la récupération complète des `synonyms`.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
import threading
from typing import Any, Dict, List, Optional

import httpx
from django.core.cache import cache

logger = logging.getLogger(__name__)

ANILIST_ENDPOINT = "https://graphql.anilist.co"
_ANILIST_POOL_LOCK = threading.Lock()
_SHARED_ANILIST_CLIENT: Optional[httpx.Client] = None


def _get_anilist_client() -> httpx.Client:
    global _SHARED_ANILIST_CLIENT
    if _SHARED_ANILIST_CLIENT is not None and not _SHARED_ANILIST_CLIENT.is_closed:
        return _SHARED_ANILIST_CLIENT
    with _ANILIST_POOL_LOCK:
        if _SHARED_ANILIST_CLIENT is None or _SHARED_ANILIST_CLIENT.is_closed:
            _SHARED_ANILIST_CLIENT = httpx.Client(
                timeout=8.0,
                headers={"Accept": "application/json", "User-Agent": "MangaTrack/1.0"},
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12, keepalive_expiry=60.0),
            )
        return _SHARED_ANILIST_CLIENT

_MEDIA_FIELDS = """
      id
      title {
        english
        romaji
        native
      }
      synonyms
      countryOfOrigin
      format
      chapters
      status
      genres
      description(asHtml: false)
      coverImage {
        extraLarge
        large
      }
      bannerImage
      staff(perPage: 4, sort: RELEVANCE) {
        nodes {
          name {
            full
          }
        }
      }
"""

SEARCH_QUERY = f"""
query ($search: String, $perPage: Int) {{
  Page(page: 1, perPage: $perPage) {{
    media(search: $search, type: MANGA, isAdult: false, sort: [SEARCH_MATCH, POPULARITY_DESC]) {{
{_MEDIA_FIELDS}
    }}
  }}
}}
"""

BY_ID_QUERY = f"""
query ($id: Int) {{
  Media(id: $id, type: MANGA) {{
{_MEDIA_FIELDS}
  }}
}}
"""


def _clean_description(raw: Optional[str]) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _map_series_type(country: Optional[str], fmt: Optional[str]) -> str:
    if (fmt or "").upper() == "NOVEL":
        return "novel"
    c = (country or "").upper()
    if c == "KR":
        return "manhwa"
    if c in ("CN", "TW", "HK"):
        return "manhua"
    return "manga"


def _normalize_media(item: Dict[str, Any]) -> Dict[str, Any]:
    title_obj = item.get("title") or {}
    en_title = (title_obj.get("english") or "").strip()
    ro_title = (title_obj.get("romaji") or "").strip()
    na_title = (title_obj.get("native") or "").strip()

    title = (en_title or ro_title or na_title or "Sans titre").strip()
    raw_synonyms = [str(s).strip() for s in (item.get("synonyms") or []) if str(s or "").strip()]

    all_titles: List[str] = []
    seen_lower = set()
    for candidate in [en_title, ro_title, na_title, *raw_synonyms]:
        if candidate and candidate.lower() not in seen_lower:
            seen_lower.add(candidate.lower())
            all_titles.append(candidate)

    cover_obj = item.get("coverImage") or {}
    cover_url = cover_obj.get("extraLarge") or cover_obj.get("large") or ""

    staff_nodes = ((item.get("staff") or {}).get("nodes") or [])
    authors: List[str] = []
    for node in staff_nodes:
        name = ((node.get("name") or {}).get("full") or "").strip()
        if name and name not in authors:
            authors.append(name)
        if len(authors) >= 2:
            break

    series_type = _map_series_type(item.get("countryOfOrigin"), item.get("format"))
    type_labels = {
        "manga": "Manga",
        "manhwa": "Manhwa",
        "manhua": "Manhua",
        "novel": "Novel",
    }

    return {
        "source": "anilist",
        "anilist_id": int(item["id"]),
        "title": title[:200],
        "alt_title": ro_title if (en_title and ro_title and ro_title.lower() != en_title.lower()) else (raw_synonyms[0] if raw_synonyms else ""),
        "synonyms": raw_synonyms[:25],
        "all_titles": all_titles[:30],
        "series_type": series_type,
        "series_type_label": type_labels.get(series_type, "Manga"),
        "author": ", ".join(authors)[:200] if authors else "",
        "total_chapters": item.get("chapters") or None,
        "cover_url": cover_url,
        "banner_url": item.get("bannerImage") or "",
        "synopsis": _clean_description(item.get("description")),
        "genres": [str(g).strip() for g in (item.get("genres") or []) if str(g).strip()][:8],
        "anilist_status": item.get("status") or "",
    }


def search_anilist_manga(query: str, per_page: int = 12) -> List[Dict[str, Any]]:
    """Recherche des mangas/manhwas/manhuas/novels sur AniList avec cache 10 min."""
    q = (query or "").strip()
    if len(q) < 2:
        return []

    cache_key = "anilist_search_v2:" + hashlib.md5(f"{q.lower()}:{per_page}".encode("utf-8")).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        resp = _get_anilist_client().post(
            ANILIST_ENDPOINT,
            json={"query": SEARCH_QUERY, "variables": {"search": q, "perPage": per_page}},
        )
        resp.raise_for_status()
        payload = resp.json()
        media = ((payload.get("data") or {}).get("Page") or {}).get("media") or []
        results = [_normalize_media(m) for m in media if m.get("id")]
        cache.set(cache_key, results, timeout=600)
        return results
    except Exception as exc:
        logger.warning("AniList search failed for %r: %s", q, exc)
        return []


def fetch_anilist_media(anilist_id: int) -> Optional[Dict[str, Any]]:
    """Récupère les métadonnées complètes d'une œuvre AniList par ID (cache 30 min)."""
    cache_key = f"anilist_media_v2:{anilist_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        resp = _get_anilist_client().post(
            ANILIST_ENDPOINT,
            json={"query": BY_ID_QUERY, "variables": {"id": int(anilist_id)}},
        )
        resp.raise_for_status()
        media = ((resp.json().get("data") or {}).get("Media"))
        if not media or not media.get("id"):
            return None
        normalized = _normalize_media(media)
        cache.set(cache_key, normalized, timeout=1800)
        return normalized
    except Exception as exc:
        logger.warning("AniList media fetch failed for id=%s: %s", anilist_id, exc)
        return None
