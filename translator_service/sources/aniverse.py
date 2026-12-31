"""
AniVerse (FR) scan source connector (`https://aniverse.fr`).

Verified Phase 0 endpoints:
- Search JSON:          GET /api/anime/search?media=manga&q=<q>&page=<p>&pageSize=<n>
- Exact AniList lookup: GET /api/manga/known?alIds=<id1,id2,...>
- Latest FR releases:   GET /manga (Next.js App Router RSC payload)
- Series chapter list:  GET /manga/<slug> (Next.js App Router RSC payload)
- Chapter page images:  GET /read/<slug>/<chapter_uuid> (Next.js App Router RSC -> cdn.onefy.me)
"""
from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from translator_service.extractor import (
    ExtractedChapter,
    ExtractedPage,
    ExtractionError,
    parse_chapter_number,
)
from .base import (
    BaseScanSource,
    SourceChapterInfo,
    SourceSeriesDetail,
    SourceSeriesSummary,
    chapter_sort_key,
    is_future_iso_datetime,
    normalize_chapter_number,
    normalize_series_type,
    parse_iso_datetime,
)

_RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.DOTALL)
_CHAPTER_READ_PATH_RE = re.compile(r"^/read/([^/]+)/([^/?#]+)", re.IGNORECASE)
_MANGA_SERIES_PATH_RE = re.compile(r"^/manga/([^/?#]+)", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def extract_nextjs_rsc_payload(html: str) -> str:
    """Decode and concatenate all Next.js App Router `self.__next_f.push([1, ...])` string payloads."""
    if not html:
        return ""
    parts: List[str] = []
    for match in _RSC_PUSH_RE.finditer(html):
        try:
            decoded = json.loads(match.group(1))
            if isinstance(decoded, str):
                parts.append(decoded)
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def _iter_json_arrays_containing(payload: str, marker: str) -> List[List[Any]]:
    """Locate and safely decode JSON arrays in an RSC stream containing a given key/marker."""
    results: List[List[Any]] = []
    if not payload or marker not in payload:
        return results
    decoder = json.JSONDecoder()
    seen_starts = set()
    search_pos = 0
    while True:
        hit = payload.find(marker, search_pos)
        if hit == -1:
            break
        search_pos = hit + len(marker)
        # Walk backward to find candidate '[' array openings
        probe = hit
        for _ in range(12):
            arr_start = payload.rfind("[", 0, probe)
            if arr_start == -1:
                break
            probe = arr_start
            if arr_start in seen_starts:
                break
            if arr_start + 1 >= len(payload) or payload[arr_start + 1] != "{":
                continue
            try:
                obj, end_idx = decoder.raw_decode(payload, arr_start)
                if isinstance(obj, list) and end_idx > hit:
                    seen_starts.add(arr_start)
                    results.append(obj)
                    search_pos = max(search_pos, end_idx)
                    break
            except json.JSONDecodeError:
                continue
    return results


def _find_json_object_containing(payload: str, marker: str) -> Optional[Dict[str, Any]]:
    """Locate and decode the smallest enclosing JSON dict containing a distinctive field marker."""
    if not payload or marker not in payload:
        return None
    decoder = json.JSONDecoder()
    hit = payload.find(marker)
    probe = hit
    for _ in range(25):
        obj_start = payload.rfind("{", 0, probe)
        if obj_start == -1:
            break
        probe = obj_start
        try:
            obj, end_idx = decoder.raw_decode(payload, obj_start)
            if isinstance(obj, dict) and end_idx > hit:
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _clean_html_summary(text: Any) -> str:
    if not text:
        return ""
    cleaned = str(text).replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _extract_title_and_alts(meta_obj: Dict[str, Any], fallback: str) -> tuple[str, List[str]]:
    """Handle both flat string titles (`title`, `titleEnglish`, ...) and AniList-style dict titles."""
    raw_title = meta_obj.get("title")
    alt_titles: List[str] = []
    title = ""

    if isinstance(raw_title, dict):
        title = str(
            raw_title.get("userPreferred")
            or raw_title.get("english")
            or raw_title.get("romaji")
            or raw_title.get("native")
            or ""
        ).strip()
        for k in ("english", "romaji", "native", "userPreferred"):
            v = str(raw_title.get(k) or "").strip()
            if v and v.lower() != title.lower() and v not in alt_titles:
                alt_titles.append(v)
    else:
        title = str(
            raw_title
            or meta_obj.get("titleEnglish")
            or meta_obj.get("titleRomaji")
            or ""
        ).strip()

    for k in ("titleEnglish", "titleRomaji", "titleNative"):
        v = str(meta_obj.get(k) or "").strip()
        if v and v.lower() != title.lower() and v not in alt_titles:
            alt_titles.append(v)

    title = html_lib.unescape(title or fallback).strip()
    alt_titles = [html_lib.unescape(a).strip() for a in alt_titles if a]
    return title, alt_titles


def _parse_int(val: Any) -> Optional[int]:
    try:
        num = int(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


class AniverseSource(BaseScanSource):
    key = "aniverse"
    name = "AniVerse"
    language = "fr"
    base_url = "https://aniverse.fr"
    priority = 10
    allowed_hosts = ("aniverse.fr", "www.aniverse.fr")
    allowed_image_hosts = ("aniverse.fr", "www.aniverse.fr", "cdn.onefy.me")

    def metadata(self) -> Dict[str, Any]:
        meta = super().metadata()
        meta["supports_anilist_lookup"] = True
        return meta

    def is_chapter_url(self, url: str) -> bool:
        if not self.matches_url(url):
            return False
        path = urlparse(url).path or ""
        return bool(_CHAPTER_READ_PATH_RE.match(path))

    def _chapter_url(self, slug: str, chapter_id: str) -> str:
        return f"{self.base_url}/read/{slug}/{chapter_id}"

    def _series_url(self, slug: str) -> str:
        return f"{self.base_url}/manga/{slug}"

    def _parse_chapter_dict(self, slug: str, item: Dict[str, Any]) -> Optional[SourceChapterInfo]:
        ch_id = str(item.get("id") or "").strip()
        ch_num = normalize_chapter_number(item.get("number"))
        if not ch_id or ch_num is None:
            return None
        published_at = parse_iso_datetime(item.get("updatedAt") or item.get("createdAt") or item.get("publishedAt"))
        premium_until = parse_iso_datetime(item.get("premiumUntil"))
        is_locked = is_future_iso_datetime(premium_until)
        return SourceChapterInfo(
            chapter_number=ch_num,
            chapter_url=self._chapter_url(slug, ch_id),
            source_chapter_id=ch_id,
            title=str(item.get("title") or "").strip()[:200],
            published_at=published_at,
            is_locked=is_locked,
            unlock_at=premium_until if is_locked else None,
            preview_image_url=str(item.get("previewImage") or "").strip()[:1000],
        )

    def _parse_series_item(self, item: Dict[str, Any]) -> Optional[SourceSeriesSummary]:
        slug = str(item.get("slug") or "").strip()
        if not slug:
            return None
        title = str(item.get("title") or item.get("titleEnglish") or item.get("titleRomaji") or slug).strip()
        alt_titles: List[str] = []
        for field_name in ("titleEnglish", "titleRomaji", "titleNative"):
            val = str(item.get(field_name) or "").strip()
            if val and val.lower() != title.lower() and val not in alt_titles:
                alt_titles.append(val)

        latest_chapters: List[SourceChapterInfo] = []
        for ch_raw in (item.get("latestChapters") or []):
            if isinstance(ch_raw, dict):
                ch = self._parse_chapter_dict(slug, ch_raw)
                if ch is not None:
                    latest_chapters.append(ch)
        latest_chapters.sort(key=lambda c: chapter_sort_key(c.chapter_number), reverse=True)
        latest_at = next((c.published_at for c in latest_chapters if c.published_at), None)

        return SourceSeriesSummary(
            source_key=self.key,
            source_series_id=slug,
            slug=slug,
            base_slug=slug,
            title=title[:200],
            series_url=self._series_url(slug),
            cover_url=str(item.get("image") or "").strip(),
            series_type=normalize_series_type(item.get("type") or item.get("format")),
            status=str(item.get("status") or "").strip().lower(),
            alt_titles=alt_titles,
            anilist_id=_parse_int(item.get("alId")),
            mal_id=_parse_int(item.get("malId")),
            latest_chapters=latest_chapters[:3],
            latest_chapter_at=latest_at,
        )

    def parse_latest_html(self, html: str, *, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        payload = extract_nextjs_rsc_payload(html)
        arrays = _iter_json_arrays_containing(payload, '"latestChapters"')
        seen_slugs = set()
        items: List[SourceSeriesSummary] = []
        for arr in arrays:
            for entry in arr:
                if not isinstance(entry, dict) or not entry.get("latestChapters"):
                    continue
                summary = self._parse_series_item(entry)
                if summary and summary.slug not in seen_slugs:
                    seen_slugs.add(summary.slug)
                    items.append(summary)

        # Sort by most recently updated chapter first
        items.sort(key=lambda s: s.latest_chapter_at or "", reverse=True)
        p = max(1, int(page))
        ps = max(1, min(60, int(page_size)))
        start = (p - 1) * ps
        return items[start : start + ps]

    def get_latest_updates(self, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        cache_key = f"aniverse:latest_html"
        html = self.cache.get(cache_key)
        if html is None:
            resp = self._http_get(f"{self.base_url}/manga", referer=f"{self.base_url}/")
            html = resp.text
            self.cache.set(cache_key, html, ttl_seconds=300.0)
        return self.parse_latest_html(html, page=page, page_size=page_size)

    def search(self, query: str, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        q = (query or "").strip()
        p = max(1, int(page))
        ps = max(1, min(48, int(page_size)))
        cache_key = f"aniverse:search:{q.lower()}:{p}:{ps}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        params: Dict[str, Any] = {
            "media": "manga",
            "page": p,
            "pageSize": ps,
        }
        if q:
            params["q"] = q
        resp = self._http_get(
            f"{self.base_url}/api/anime/search",
            params=params,
            accept="application/json",
            referer=f"{self.base_url}/search?media=manga",
        )
        try:
            body = resp.json()
        except ValueError as exc:
            raise ExtractionError("Réponse JSON invalide lors de la recherche sur AniVerse.") from exc

        rows = body.get("data") if isinstance(body, dict) else []
        results: List[SourceSeriesSummary] = []
        for entry in (rows or []):
            if isinstance(entry, dict):
                summary = self._parse_series_item(entry)
                if summary:
                    results.append(summary)

        self.cache.set(cache_key, results, ttl_seconds=120.0)
        return results

    def resolve_known_anilist_ids(self, anilist_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        clean_ids = sorted({int(x) for x in anilist_ids if isinstance(x, int) and x > 0})
        if not clean_ids:
            return {}

        resolved: Dict[int, Dict[str, Any]] = {}
        batch_size = 50
        for i in range(0, len(clean_ids), batch_size):
            batch = clean_ids[i : i + batch_size]
            batch_key = f"aniverse:known:{','.join(str(x) for x in batch)}"
            cached = self.cache.get(batch_key)
            if cached is None:
                resp = self._http_get(
                    f"{self.base_url}/api/manga/known",
                    params={"alIds": ",".join(str(x) for x in batch)},
                    accept="application/json",
                    referer=f"{self.base_url}/manga",
                )
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise ExtractionError("Réponse JSON invalide sur /api/manga/known d'AniVerse.") from exc
                cached = data.get("items") if isinstance(data, dict) else []
                self.cache.set(batch_key, cached, ttl_seconds=300.0)

            for item in (cached or []):
                if not isinstance(item, dict):
                    continue
                al_id = _parse_int(item.get("alId"))
                slug = str(item.get("id") or item.get("slug") or "").strip()
                if al_id and slug:
                    resolved[al_id] = {
                        "anilist_id": al_id,
                        "slug": slug,
                        "title": str(item.get("title") or "").strip(),
                        "series_url": self._series_url(slug),
                    }
        return resolved

    def parse_series_html(self, html: str, *, series_url: str, fallback_slug: str = "") -> SourceSeriesDetail:
        payload = extract_nextjs_rsc_payload(html)
        path_match = _MANGA_SERIES_PATH_RE.match(urlparse(series_url).path or "")
        slug = (path_match.group(1) if path_match else "") or fallback_slug

        meta_obj = _find_json_object_containing(payload, '"authors"') or _find_json_object_containing(
            payload, '"alId"'
        )
        if isinstance(meta_obj, dict) and meta_obj.get("slug"):
            slug = str(meta_obj.get("slug")).strip() or slug

        if not slug:
            raise ExtractionError("Impossible d'identifier le slug de la série sur AniVerse.")

        title = ""
        alt_titles: List[str] = []
        cover_url = ""
        description = ""
        author = ""
        genres: List[str] = []
        series_type = "manga"
        status = ""
        anilist_id = None
        mal_id = None

        if isinstance(meta_obj, dict):
            title, alt_titles = _extract_title_and_alts(meta_obj, slug)
            cover_url = str(meta_obj.get("image") or meta_obj.get("coverImage") or "").strip()
            description = _clean_html_summary(meta_obj.get("description") or "")
            authors = meta_obj.get("authors")
            if isinstance(authors, list) and authors:
                author = ", ".join(str(a).strip() for a in authors if str(a).strip())[:200]
            raw_genres = meta_obj.get("genres")
            if isinstance(raw_genres, list):
                genres = [str(g).strip() for g in raw_genres if str(g).strip()][:12]
            series_type = normalize_series_type(meta_obj.get("type") or meta_obj.get("format"))
            status = str(meta_obj.get("status") or "").strip().lower()
            anilist_id = _parse_int(meta_obj.get("alId"))
            mal_id = _parse_int(meta_obj.get("malId"))

        if not title:
            t_match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
            raw_t = html_lib.unescape(t_match.group(1).strip()) if t_match else slug
            title = re.sub(r"\s*\|\s*Aniverse.*$", "", raw_t, flags=re.IGNORECASE).strip() or slug

        # Extract full chapter list from RSC payload
        chapters: List[SourceChapterInfo] = []
        seen_ids = set()
        for marker in ('"previewImage"', '"updatedAt"'):
            arrays = _iter_json_arrays_containing(payload, marker)
            for arr in arrays:
                parsed_here: List[SourceChapterInfo] = []
                for entry in arr:
                    if not isinstance(entry, dict) or "number" not in entry or "id" not in entry:
                        continue
                    ch = self._parse_chapter_dict(slug, entry)
                    if ch and ch.source_chapter_id not in seen_ids:
                        parsed_here.append(ch)
                if len(parsed_here) > len(chapters):
                    chapters = parsed_here
            if chapters:
                break

        chapters.sort(key=lambda c: chapter_sort_key(c.chapter_number), reverse=True)
        latest_at = next((c.published_at for c in chapters if c.published_at), None)

        return SourceSeriesDetail(
            source_key=self.key,
            source_series_id=slug,
            slug=slug,
            base_slug=slug,
            title=title[:200],
            series_url=self._series_url(slug),
            cover_url=cover_url,
            series_type=series_type,
            status=status,
            alt_titles=alt_titles,
            anilist_id=anilist_id,
            mal_id=mal_id,
            latest_chapters=chapters[:3],
            latest_chapter_at=latest_at,
            description=description,
            author=author,
            genres=genres,
            chapters=chapters,
        )

    def get_series_chapters(self, series_url: str, source_series_id: str = "") -> SourceSeriesDetail:
        target_url = series_url or (self._series_url(source_series_id) if source_series_id else "")
        if not target_url:
            raise ExtractionError("URL ou slug de série AniVerse manquant.")
        cache_key = f"aniverse:series:{target_url}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        resp = self._http_get(target_url, referer=f"{self.base_url}/manga")
        detail = self.parse_series_html(resp.text, series_url=str(resp.url), fallback_slug=source_series_id)
        self.cache.set(cache_key, detail, ttl_seconds=120.0)
        return detail

    def parse_chapter_html(self, html: str, *, chapter_url: str) -> ExtractedChapter:
        payload = extract_nextjs_rsc_payload(html)
        parsed_url = urlparse(chapter_url)
        match = _CHAPTER_READ_PATH_RE.match(parsed_url.path or "")
        slug = match.group(1) if match else ""
        series_page_url = self._series_url(slug) if slug else None

        # Extract ordered page image URLs from RSC JSON array: [{"id": ..., "width": ..., "height": ..., "src": "https://cdn.onefy.me/raw/manga/..."}]
        page_urls: List[str] = []
        seen_urls = set()
        for arr in _iter_json_arrays_containing(payload, '"src"'):
            candidate: List[str] = []
            for entry in arr:
                if not isinstance(entry, dict):
                    continue
                src = str(entry.get("src") or "").strip()
                if not src.startswith(("http://", "https://")):
                    continue
                if any(bad in src.lower() for bad in ("poster-", "banner-", "chapter-thumbs", "/og/")):
                    continue
                candidate.append(src)
            if len(candidate) > len(page_urls):
                page_urls = candidate

        # Fallback regex on raw/manga CDN URLs inside RSC if array shape ever shifts
        if not page_urls:
            for raw_url in re.findall(
                r"https://cdn\.onefy\.me/raw/manga/[^\"'\s<>\\]+\.(?:webp|jpg|jpeg|png|avif)",
                payload,
                re.IGNORECASE,
            ):
                if raw_url not in seen_urls:
                    seen_urls.add(raw_url)
                    page_urls.append(raw_url)

        if not page_urls:
            raise ExtractionError(
                "Aucune planche trouvée sur ce chapitre AniVerse (chapitre peut-être verrouillé ou indisponible).",
                blocked=False,
            )

        # Title & chapter number
        t_match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
        raw_title = html_lib.unescape(t_match.group(1).strip()) if t_match else ""
        title = re.sub(r"\s*\|\s*Aniverse.*$", "", raw_title, flags=re.IGNORECASE).strip() or slug or "Chapitre AniVerse"

        ch_num_int: Optional[int] = None
        ch_num_dec = normalize_chapter_number(
            re.search(r"(?:chapitre|chapter|ch\.?)\s*([0-9]+(?:\.[0-9]+)?)", title, re.IGNORECASE).group(1)
            if re.search(r"(?:chapitre|chapter|ch\.?)\s*([0-9]+(?:\.[0-9]+)?)", title, re.IGNORECASE)
            else None
        )
        if ch_num_dec is not None:
            try:
                ch_num_int = int(float(ch_num_dec))
            except ValueError:
                ch_num_int = parse_chapter_number(title)
        else:
            ch_num_int = parse_chapter_number(title)

        series_title_hint = re.sub(
            r"\s*[-–—:]\s*(?:chapitre|chapter|ch\.?)\s*\d+.*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip() or None

        pages = [ExtractedPage(index=idx, url=u) for idx, u in enumerate(page_urls, start=1)]
        return ExtractedChapter(
            title=title[:250],
            source_url=chapter_url,
            source_site="aniverse.fr",
            referer=f"{self.base_url}/",
            chapter_number=ch_num_int,
            pages=pages,
            prev_chapter_url=None,
            next_chapter_url=None,
            series_title_hint=series_title_hint,
            series_page_url=series_page_url,
        )

    def get_chapter_pages(self, chapter_url: str) -> ExtractedChapter:
        resp = self._http_get(chapter_url, referer=f"{self.base_url}/manga")
        return self.parse_chapter_html(resp.text, chapter_url=str(resp.url))
