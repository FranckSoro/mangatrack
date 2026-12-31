"""
Asura Scans (EN) scan source connector (`https://asurascans.com`).

Verified Phase 0 endpoints:
- Search JSON:          GET /api/search?q=<q>
- Latest EN releases:   GET /comics (<astro-island> LatestUpdates)
- Series chapter list:  GET /comics/<slug>-<hash> (<astro-island> ChapterListReact, with hash auto-healing)
- Chapter page images:  GET /comics/<slug>-<hash>/chapter/<num> (<astro-island> ChapterReader -> cdn.asurascans.com)
"""
from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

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

_ASTRO_ISLAND_RE = re.compile(
    r'<astro-island[^>]+component-url="([^"]+)"[^>]*props="([^"]*)"',
    re.IGNORECASE,
)
_ASURA_HASH_SUFFIX_RE = re.compile(r"-[a-f0-9]{6,10}$", re.IGNORECASE)
_ASURA_CHAPTER_PATH_RE = re.compile(r"^/comics/([^/]+)/chapter/([^/?#]+)", re.IGNORECASE)
_ASURA_SERIES_PATH_RE = re.compile(r"^/comics/([^/?#]+)", re.IGNORECASE)


def strip_asura_hash(slug: str) -> str:
    """Strip Asura Scans' rotating short hex hash suffix (e.g. 'solo-leveling-c987e2a8' -> 'solo-leveling')."""
    clean = (slug or "").strip().strip("/")
    return _ASURA_HASH_SUFFIX_RE.sub("", clean)


def decode_astro_prop(val: Any) -> Any:
    """Decode Astro's serialized island prop representation (`[0, scalar/dict]`, `[1, list]`)."""
    if isinstance(val, list) and len(val) == 2 and isinstance(val[0], int):
        tag, inner = val
        if tag == 0:
            if isinstance(inner, dict):
                return {k: decode_astro_prop(v) for k, v in inner.items()}
            return inner
        if tag == 1 and isinstance(inner, list):
            return [decode_astro_prop(item) for item in inner]
        return inner
    if isinstance(val, dict):
        return {k: decode_astro_prop(v) for k, v in val.items()}
    return val


def extract_astro_island_props(page_html: str, component_hint: str) -> Optional[Dict[str, Any]]:
    """Find an `<astro-island>` matching `component_hint` and return its decoded props dict."""
    if not page_html:
        return None
    hint_lower = component_hint.lower()
    for match in _ASTRO_ISLAND_RE.finditer(page_html):
        comp_url, raw_props = match.group(1), match.group(2)
        if hint_lower not in comp_url.lower():
            continue
        try:
            unescaped = html_lib.unescape(raw_props)
            decoded = decode_astro_prop(json.loads(unescaped))
            if isinstance(decoded, dict):
                return decoded
        except (ValueError, TypeError):
            continue
    return None


def _clean_asura_title(raw: Any) -> str:
    if not raw or isinstance(raw, (list, dict)):
        return ""
    text = str(raw).strip()
    if text in ("0", "None", "null"):
        return ""
    return text[:200]


class AsuraScansSource(BaseScanSource):
    key = "asurascans"
    name = "Asura Scans"
    language = "en"
    base_url = "https://asurascans.com"
    priority = 20
    allowed_hosts = ("asurascans.com", "www.asurascans.com", "asuracomic.net", "www.asuracomic.net")
    allowed_image_hosts = (
        "asurascans.com",
        "cdn.asurascans.com",
        "asuracomic.net",
        "gg.asuracomic.net",
    )

    def is_chapter_url(self, url: str) -> bool:
        if not self.matches_url(url):
            return False
        path = urlparse(url).path or ""
        return bool(_ASURA_CHAPTER_PATH_RE.match(path))

    def _abs_url(self, path_or_url: str) -> str:
        raw = (path_or_url or "").strip()
        if not raw:
            return self.base_url
        if raw.startswith(("http://", "https://")):
            return raw
        return urljoin(f"{self.base_url}/", raw.lstrip("/"))

    def _chapter_url_from_public_path(self, series_public_url: str, chapter_num: str) -> str:
        base = self._abs_url(series_public_url).rstrip("/")
        return f"{base}/chapter/{chapter_num}"

    def _parse_chapter_entry(self, series_public_url: str, entry: Dict[str, Any]) -> Optional[SourceChapterInfo]:
        raw_num = entry.get("number")
        if raw_num is None or raw_num == "":
            raw_num = entry.get("name")
        if raw_num is None or raw_num == "":
            raw_num = entry.get("slug")
        ch_num = normalize_chapter_number(raw_num)
        if ch_num is None:
            return None
        try:
            if float(ch_num) >= 5000:
                return None
        except ValueError:
            return None
        published_at = parse_iso_datetime(entry.get("published_at") or entry.get("created_at"))
        early_until = parse_iso_datetime(entry.get("early_access_until"))
        is_locked = bool(entry.get("is_premium")) or is_future_iso_datetime(early_until)
        return SourceChapterInfo(
            chapter_number=ch_num,
            chapter_url=self._chapter_url_from_public_path(series_public_url, ch_num),
            source_chapter_id=str(entry.get("id") or ch_num),
            title=_clean_asura_title(entry.get("title")),
            published_at=published_at,
            is_locked=is_locked,
            unlock_at=early_until if is_locked else None,
        )

    def parse_latest_html(self, page_html: str, *, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        props = extract_astro_island_props(page_html, "LatestUpdates")
        if not props or not isinstance(props.get("chapters"), list):
            return []

        grouped: Dict[str, SourceSeriesSummary] = {}
        order: List[str] = []

        for ch_entry in props["chapters"]:
            if not isinstance(ch_entry, dict):
                continue
            base_slug = strip_asura_hash(str(ch_entry.get("comic_slug") or ""))
            public_url = str(ch_entry.get("comic_public_url") or "").strip()
            if not base_slug and public_url:
                m = _ASURA_SERIES_PATH_RE.match(urlparse(self._abs_url(public_url)).path)
                if m:
                    base_slug = strip_asura_hash(m.group(1))
            if not base_slug:
                continue

            if not public_url:
                public_url = f"/comics/{base_slug}"
            series_abs_url = self._abs_url(public_url)
            full_slug = urlparse(series_abs_url).path.rstrip("/").rsplit("/", 1)[-1]

            ch_info = self._parse_chapter_entry(public_url, ch_entry)
            if base_slug not in grouped:
                order.append(base_slug)
                grouped[base_slug] = SourceSeriesSummary(
                    source_key=self.key,
                    source_series_id=base_slug,
                    slug=full_slug,
                    base_slug=base_slug,
                    title=str(ch_entry.get("comic_name") or base_slug).strip()[:200],
                    series_url=series_abs_url,
                    cover_url=str(ch_entry.get("comic_cover") or "").strip(),
                    series_type="manhwa",
                    status="ongoing",
                    latest_chapters=[],
                    latest_chapter_at=ch_info.published_at if ch_info else None,
                )

            summary = grouped[base_slug]
            if ch_info:
                if all(c.chapter_number != ch_info.chapter_number for c in summary.latest_chapters):
                    summary.latest_chapters.append(ch_info)
                if ch_info.published_at and (
                    not summary.latest_chapter_at or ch_info.published_at > summary.latest_chapter_at
                ):
                    summary.latest_chapter_at = ch_info.published_at

        items: List[SourceSeriesSummary] = []
        for key in order:
            s = grouped[key]
            s.latest_chapters.sort(key=lambda c: chapter_sort_key(c.chapter_number), reverse=True)
            unlocked = [c for c in s.latest_chapters if not c.is_locked]
            s.latest_chapters = (unlocked[:3] if unlocked else s.latest_chapters[:3])
            items.append(s)

        p = max(1, int(page))
        ps = max(1, min(60, int(page_size)))
        start = (p - 1) * ps
        return items[start : start + ps]

    def get_latest_updates(self, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        cache_key = "asurascans:latest_html"
        page_html = self.cache.get(cache_key)
        if page_html is None:
            resp = self._http_get(f"{self.base_url}/comics", referer=f"{self.base_url}/")
            page_html = resp.text
            self.cache.set(cache_key, page_html, ttl_seconds=300.0)
        return self.parse_latest_html(page_html, page=page, page_size=page_size)

    def parse_search_json(self, body: Dict[str, Any], *, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        rows = body.get("data") if isinstance(body, dict) else []
        results: List[SourceSeriesSummary] = []
        for entry in (rows or []):
            if not isinstance(entry, dict):
                continue
            base_slug = strip_asura_hash(str(entry.get("slug") or ""))
            public_url = str(entry.get("public_url") or "").strip() or (f"/comics/{base_slug}" if base_slug else "")
            if not base_slug or not public_url:
                continue
            series_abs_url = self._abs_url(public_url)
            full_slug = urlparse(series_abs_url).path.rstrip("/").rsplit("/", 1)[-1]
            title = str(entry.get("title") or base_slug).strip()[:200]
            alt_titles = [
                str(a).strip()
                for a in (entry.get("alt_titles") or [])
                if str(a).strip() and str(a).strip().lower() != title.lower()
            ][:12]

            latest_chapters: List[SourceChapterInfo] = []
            for ch_raw in (entry.get("latest_chapters") or []):
                if isinstance(ch_raw, dict):
                    ch = self._parse_chapter_entry(public_url, ch_raw)
                    if ch:
                        latest_chapters.append(ch)
            latest_chapters.sort(key=lambda c: chapter_sort_key(c.chapter_number), reverse=True)
            latest_at = parse_iso_datetime(entry.get("last_chapter_at")) or next(
                (c.published_at for c in latest_chapters if c.published_at), None
            )

            results.append(
                SourceSeriesSummary(
                    source_key=self.key,
                    source_series_id=base_slug,
                    slug=full_slug,
                    base_slug=base_slug,
                    title=title,
                    series_url=series_abs_url,
                    cover_url=str(entry.get("cover") or "").strip(),
                    series_type=normalize_series_type(entry.get("type")),
                    status=str(entry.get("status") or "").strip().lower(),
                    alt_titles=alt_titles,
                    latest_chapters=latest_chapters[:3],
                    latest_chapter_at=latest_at,
                )
            )

        p = max(1, int(page))
        ps = max(1, min(48, int(page_size)))
        start = (p - 1) * ps
        return results[start : start + ps]

    def search(self, query: str, page: int = 1, page_size: int = 24) -> List[SourceSeriesSummary]:
        q = (query or "").strip()
        if not q:
            return self.get_latest_updates(page=page, page_size=page_size)
        cache_key = f"asurascans:search:{q.lower()}"
        body = self.cache.get(cache_key)
        if body is None:
            resp = self._http_get(
                f"{self.base_url}/api/search",
                params={"q": q},
                accept="application/json",
                referer=f"{self.base_url}/comics",
            )
            try:
                body = resp.json()
            except ValueError as exc:
                raise ExtractionError("Réponse JSON invalide lors de la recherche sur Asura Scans.") from exc
            self.cache.set(cache_key, body, ttl_seconds=120.0)
        return self.parse_search_json(body, page=page, page_size=page_size)

    def _heal_series_url_by_slug(self, base_slug: str) -> Optional[str]:
        """Auto-heal a stale Asura Scans hash URL by searching the clean base slug via /api/search."""
        query = base_slug.replace("-", " ").strip()
        if not query:
            return None
        candidates = self.search(query, page=1, page_size=10)
        for cand in candidates:
            if cand.base_slug.lower() == base_slug.lower():
                return cand.series_url
        return candidates[0].series_url if candidates else None

    def parse_series_html(self, page_html: str, *, series_url: str, fallback_slug: str = "") -> SourceSeriesDetail:
        cl_props = extract_astro_island_props(page_html, "ChapterListReact") or {}
        public_url = str(cl_props.get("publicUrl") or "").strip()
        resolved_url = self._abs_url(public_url) if public_url else series_url

        path_match = _ASURA_SERIES_PATH_RE.match(urlparse(resolved_url).path or "")
        full_slug = (path_match.group(1) if path_match else "") or fallback_slug
        base_slug = strip_asura_hash(str(cl_props.get("seriesSlug") or full_slug or fallback_slug))
        if not base_slug:
            raise ExtractionError("Impossible d'identifier la série Asura Scans.")

        soup = BeautifulSoup(page_html, "html.parser")
        h1 = soup.find("h1")
        og_title = soup.find("meta", property="og:title")
        raw_title = (
            (h1.get_text(" ", strip=True) if h1 else "")
            or (og_title.get("content") if og_title and og_title.get("content") else "")
            or (soup.title.get_text(" ", strip=True) if soup.title else "")
            or base_slug
        )
        title = re.sub(r"\s*[-–—|]\s*Asura\s*Scans?.*$", "", raw_title, flags=re.IGNORECASE).strip() or base_slug

        cover_url = str(cl_props.get("coverUrl") or "").strip()
        if not cover_url:
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                cover_url = str(og_img["content"]).strip()

        og_desc = soup.find("meta", property="og:description")
        description = str(og_desc.get("content") or "").strip() if og_desc else ""
        genres = []
        for a in soup.select('a[href*="/genres/"]'):
            g = a.get_text(" ", strip=True)
            if g and g not in genres:
                genres.append(g)
        genres = genres[:12]

        chapters: List[SourceChapterInfo] = []
        seen_nums = set()
        raw_chapters = cl_props.get("chapters") if isinstance(cl_props.get("chapters"), list) else []
        for entry in raw_chapters:
            if not isinstance(entry, dict):
                continue
            ch = self._parse_chapter_entry(public_url or resolved_url, entry)
            if ch and ch.chapter_number not in seen_nums:
                seen_nums.add(ch.chapter_number)
                chapters.append(ch)

        chapters.sort(key=lambda c: chapter_sort_key(c.chapter_number), reverse=True)
        latest_at = next((c.published_at for c in chapters if c.published_at), None)

        return SourceSeriesDetail(
            source_key=self.key,
            source_series_id=base_slug,
            slug=full_slug or base_slug,
            base_slug=base_slug,
            title=title[:200],
            series_url=resolved_url,
            cover_url=cover_url,
            series_type="manhwa",
            status="",
            latest_chapters=chapters[:3],
            latest_chapter_at=latest_at,
            description=description,
            genres=genres,
            chapters=chapters,
        )

    def get_series_chapters(self, series_url: str, source_series_id: str = "") -> SourceSeriesDetail:
        base_slug = strip_asura_hash(source_series_id)
        if not base_slug and series_url:
            m = _ASURA_SERIES_PATH_RE.match(urlparse(series_url).path or "")
            if m:
                base_slug = strip_asura_hash(m.group(1))

        target_url = series_url
        if not target_url and base_slug:
            target_url = self._heal_series_url_by_slug(base_slug) or f"{self.base_url}/comics/{base_slug}"
        if not target_url:
            raise ExtractionError("URL ou slug de série Asura Scans manquant.")

        cache_key = f"asurascans:series:{base_slug or target_url}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        resp = self._http_get(target_url, referer=f"{self.base_url}/comics", allow_404=True)
        if resp.status_code == 404 and base_slug:
            healed_url = self._heal_series_url_by_slug(base_slug)
            if healed_url and healed_url != target_url:
                resp = self._http_get(healed_url, referer=f"{self.base_url}/comics")
            else:
                raise ExtractionError("Série introuvable sur Asura Scans (HTTP 404).")

        detail = self.parse_series_html(resp.text, series_url=str(resp.url), fallback_slug=base_slug)
        self.cache.set(cache_key, detail, ttl_seconds=120.0)
        return detail

    def parse_chapter_html(self, page_html: str, *, chapter_url: str) -> ExtractedChapter:
        cr_props = extract_astro_island_props(page_html, "ChapterReader")
        if not cr_props:
            raise ExtractionError(
                "Impossible de lire les données du lecteur Asura Scans sur ce chapitre."
            )

        if cr_props.get("isLocked"):
            raise ExtractionError(
                "Ce chapitre est temporairement verrouillé en accès anticipé payant sur Asura Scans.",
                blocked=False,
            )

        raw_pages = cr_props.get("pages") if isinstance(cr_props.get("pages"), list) else []
        page_urls: List[str] = []
        for p in raw_pages:
            if isinstance(p, dict) and p.get("url"):
                u = str(p["url"]).strip()
                if u.startswith(("http://", "https://")):
                    page_urls.append(u)
            elif isinstance(p, str) and p.startswith(("http://", "https://")):
                page_urls.append(p.strip())

        if not page_urls:
            raise ExtractionError("Aucune planche trouvée dans ce chapitre Asura Scans.")

        series_slug = str(cr_props.get("seriesSlug") or "").strip()
        series_name = str(cr_props.get("seriesName") or "").strip()
        series_public_url = f"/comics/{series_slug}" if series_slug else ""
        series_page_url = self._abs_url(series_public_url) if series_public_url else None

        ch_num_str = normalize_chapter_number(cr_props.get("chapterNumber") or cr_props.get("chapterName"))
        ch_num_int: Optional[int] = None
        if ch_num_str is not None:
            try:
                ch_num_int = int(float(ch_num_str))
            except ValueError:
                ch_num_int = parse_chapter_number(chapter_url)
        else:
            ch_num_int = parse_chapter_number(chapter_url)

        prev_url = None
        prev_ch = cr_props.get("prevChapter")
        if isinstance(prev_ch, dict) and series_public_url:
            prev_num = normalize_chapter_number(prev_ch.get("number") or prev_ch.get("slug"))
            if prev_num:
                prev_url = self._chapter_url_from_public_path(series_public_url, prev_num)

        next_url = None
        next_ch = cr_props.get("nextChapter")
        if isinstance(next_ch, dict) and series_public_url:
            next_num = normalize_chapter_number(next_ch.get("number") or next_ch.get("slug"))
            if next_num:
                next_url = self._chapter_url_from_public_path(series_public_url, next_num)

        title = f"{series_name} - Chapter {ch_num_str}" if (series_name and ch_num_str) else (series_name or "Asura Scans")
        pages = [ExtractedPage(index=idx, url=u) for idx, u in enumerate(page_urls, start=1)]

        return ExtractedChapter(
            title=title[:250],
            source_url=chapter_url,
            source_site="asurascans.com",
            referer=f"{self.base_url}/",
            chapter_number=ch_num_int,
            pages=pages,
            prev_chapter_url=prev_url,
            next_chapter_url=next_url,
            series_title_hint=series_name or None,
            series_page_url=series_page_url,
        )

    def get_chapter_pages(self, chapter_url: str) -> ExtractedChapter:
        resp = self._http_get(chapter_url, referer=f"{self.base_url}/comics")
        return self.parse_chapter_html(resp.text, chapter_url=str(resp.url))
