"""
Multi-site chapter image extractor with SSRF protection.
Extracts ordered manga/webtoon page image URLs without storing any images permanently.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
}

# Common non-chapter image URL patterns to exclude
EXCLUDED_URL_PATTERNS = re.compile(
    r"(logo|avatar|icon|favicon|banner|sponsor|discord|patreon|ko-fi|kofi|"
    r"paypal|credit|recruit|donate|ads?/|advert|pixel|tracker|gravatar|"
    r"emoji|badge|thumb|spinner|loading|placeholder|blank\.gif|\.svg(\?|$)|"
    r"/covers?/|cover[-_.]|thumbnail)",
    re.IGNORECASE,
)

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".bmp")

# CSS selectors prioritized for well-known scanlation / webtoon platforms
CHAPTER_CONTAINER_SELECTORS = [
    ".reading-content",          # WordPress Madara theme (very common)
    "#readerarea",               # MangaStream / Themesia theme
    "#_imageList",               # Naver / LINE Webtoon
    ".container-chapter-reader", # Manganelo / Mangakakalot family
    ".chapter-content",
    ".reader-content",
    ".viewer-cnt",
    ".page-break",
    "#chapter-reader",
    "[data-chapter-images]",
    "main article",
    "main",
]

# Markers indicating anti-bot / JS-only gate (we never bypass these; we report cleanly)
BLOCK_MARKERS = (
    "cf-browser-verification",
    "challenge-platform",
    "just a moment...",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "ddos-guard",
    "hcaptcha",
    "g-recaptcha",
)


class ExtractionError(Exception):
    """Raised when a chapter URL cannot be extracted cleanly."""

    def __init__(self, message: str, blocked: bool = False):
        super().__init__(message)
        self.blocked = blocked


@dataclass
class ExtractedPage:
    index: int
    url: str


@dataclass
class ExtractedChapter:
    title: str
    source_url: str
    source_site: str
    referer: str
    chapter_number: Optional[int] = None
    pages: List[ExtractedPage] = field(default_factory=list)
    next_chapter_url: Optional[str] = None
    prev_chapter_url: Optional[str] = None


def validate_public_url(url: str) -> str:
    """Validate URL scheme and block private/local network addresses (SSRF protection)."""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ExtractionError("URL invalide. Utilisez un lien commençant par http:// ou https://.")

    hostname = parsed.hostname
    if not hostname:
        raise ExtractionError("Nom d'hôte manquant dans l'URL.")

    lowered = hostname.lower()
    if lowered in ("localhost", "localhost.localdomain") or lowered.endswith(".local"):
        raise ExtractionError("Accès aux adresses locales interdit.")

    try:
        addr_info = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ExtractionError(f"Impossible de résoudre le domaine « {hostname} ».") from exc

    for _, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ExtractionError("Accès aux réseaux privés/internes interdit.")

    return url


def parse_chapter_number(text: str) -> Optional[int]:
    """Best-effort extraction of an integer chapter number from a title or URL."""
    patterns = [
        r"(?:chapter|chapitre|chap|ch|episode|ep)\.?\s*[-_:/#]?\s*(\d+)",
        r"/(\d+)(?:/|$)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text or "", re.IGNORECASE)
        if match:
            try:
                num = int(match.group(1))
                if 0 < num < 100000:
                    return num
            except ValueError:
                pass
    return None


def _extract_mangadex_chapter(url: str, chapter_id: str) -> ExtractedChapter:
    """Use MangaDex official public API (fast, reliable, zero scraping needed)."""
    with httpx.Client(timeout=20.0, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
        meta_resp = client.get(f"https://api.mangadex.org/chapter/{chapter_id}?includes[]=manga")
        if meta_resp.status_code != 200:
            raise ExtractionError("Impossible de récupérer les métadonnées du chapitre sur MangaDex.")
        meta_json = meta_resp.json().get("data", {})
        attrs = meta_json.get("attributes", {})
        ch_num_str = attrs.get("chapter") or ""
        ch_title = attrs.get("title") or ""

        manga_title = ""
        manga_id = None
        for rel in meta_json.get("relationships", []):
            if rel.get("type") == "manga":
                manga_id = rel.get("id")
                titles = rel.get("attributes", {}).get("title", {})
                manga_title = titles.get("en") or titles.get("fr") or next(iter(titles.values()), "")
                break

        display_title = " — ".join(
            part for part in [manga_title, f"Chapitre {ch_num_str}" if ch_num_str else "", ch_title] if part
        ) or f"MangaDex {chapter_id[:8]}"

        at_home_resp = client.get(f"https://api.mangadex.org/at-home/server/{chapter_id}")
        if at_home_resp.status_code != 200:
            raise ExtractionError("Impossible de récupérer les planches depuis MangaDex.")
        at_home = at_home_resp.json()
        base_url = at_home.get("baseUrl")
        ch_data = at_home.get("chapter", {})
        ch_hash = ch_data.get("hash")
        files = ch_data.get("data") or ch_data.get("dataSaver") or []
        quality_path = "data" if ch_data.get("data") else "data-saver"

        if not base_url or not ch_hash or not files:
            raise ExtractionError("Aucune planche trouvée pour ce chapitre MangaDex (peut-être hébergé sur un site externe).")

        pages = [
            ExtractedPage(index=i + 1, url=f"{base_url}/{quality_path}/{ch_hash}/{fname}")
            for i, fname in enumerate(files)
        ]

        ch_num = None
        ch_float = None
        if ch_num_str:
            try:
                ch_float = float(ch_num_str)
                ch_num = int(ch_float)
            except ValueError:
                ch_num = None

        # Best-effort MangaDex official feed lookup for true prev/next UUID chapter URLs
        next_url = None
        prev_url = None
        translated_lang = attrs.get("translatedLanguage")
        if manga_id and ch_float is not None:
            try:
                params = {"order[chapter]": "asc", "limit": 200}
                if translated_lang:
                    params["translatedLanguage[]"] = translated_lang
                feed_resp = client.get(f"https://api.mangadex.org/manga/{manga_id}/feed", params=params, timeout=6.0)
                if feed_resp.status_code == 200:
                    seen_nums = []
                    for item in feed_resp.json().get("data", []):
                        c_str = (item.get("attributes") or {}).get("chapter")
                        c_id = item.get("id")
                        if not c_str or not c_id:
                            continue
                        try:
                            c_val = float(c_str)
                        except ValueError:
                            continue
                        if not any(abs(v - c_val) < 1e-6 for v, _ in seen_nums):
                            seen_nums.append((c_val, c_id))
                    seen_nums.sort(key=lambda x: x[0])
                    for val, cid in seen_nums:
                        if val < ch_float - 1e-6:
                            prev_url = f"https://mangadex.org/chapter/{cid}"
                        elif val > ch_float + 1e-6 and next_url is None:
                            next_url = f"https://mangadex.org/chapter/{cid}"
                            break
            except Exception:
                pass

        return ExtractedChapter(
            title=display_title[:250],
            source_url=url,
            source_site="mangadex.org",
            referer="https://mangadex.org/",
            chapter_number=ch_num,
            pages=pages,
            next_chapter_url=next_url,
            prev_chapter_url=prev_url,
        )


def _pick_image_src(tag, base_url: str) -> Optional[str]:
    """Extract the best lazy-loaded or standard image URL from an <img> tag."""
    attr_priority = (
        "data-src",
        "data-lazy-src",
        "data-original",
        "data-url",
        "data-cfsrc",
        "data-full-url",
        "src",
    )
    for attr in attr_priority:
        val = tag.get(attr)
        if not val:
            continue
        val = val.strip()
        if not val or val.startswith("data:"):
            continue
        return urljoin(base_url, val)

    srcset = tag.get("srcset") or tag.get("data-srcset")
    if srcset:
        candidates = [item.strip().split(" ")[0] for item in srcset.split(",") if item.strip()]
        if candidates:
            return urljoin(base_url, candidates[-1])
    return None


def _is_likely_manga_image(img_url: str, tag) -> bool:
    """Filter out UI icons, ads, avatars, and tiny thumbnails."""
    if not img_url or EXCLUDED_URL_PATTERNS.search(img_url):
        return False

    # Check explicit tiny dimensions on the tag
    for dim_attr in ("width", "height"):
        raw = tag.get(dim_attr)
        if raw:
            digits = re.sub(r"[^\d]", "", str(raw))
            if digits and int(digits) < 150:
                return False

    parsed = urlparse(img_url)
    path_lower = parsed.path.lower()
    if any(path_lower.endswith(ext) for ext in IMAGE_EXTENSIONS):
        return True

    # Many CDNs serve images without file extensions (e.g. /cdn-cgi/image or query params)
    if any(token in img_url.lower() for token in ("image", "img", "manga", "chapter", "comic", "webtoon", "media", "uploads", "wp-content")):
        return True

    return False


def _extract_images_from_scripts(html: str, base_url: str) -> List[str]:
    """Fallback: extract chapter image URLs embedded in JS arrays (e.g. ts_reader.run)."""
    urls: List[str] = []
    # Match quoted image URLs inside JS objects/arrays
    matches = re.findall(
        r'["\'](https?:\\?/\\?/[^"\']+\.(?:jpg|jpeg|png|webp|avif)(?:\?[^"\']*)?)["\']',
        html,
        re.IGNORECASE,
    )
    seen = set()
    for raw in matches:
        cleaned = raw.replace("\\/", "/")
        if EXCLUDED_URL_PATTERNS.search(cleaned):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def extract_chapter_from_url(url: str) -> ExtractedChapter:
    """Extract ordered chapter page URLs from a manga/webtoon chapter URL."""
    clean_url = validate_public_url(url)
    parsed = urlparse(clean_url)
    host = (parsed.hostname or "").lower()

    # 1. Direct image URL (single page)
    if any(parsed.path.lower().endswith(ext) for ext in IMAGE_EXTENSIONS):
        return ExtractedChapter(
            title=parsed.path.rsplit("/", 1)[-1] or "Planche",
            source_url=clean_url,
            source_site=host,
            referer=f"{parsed.scheme}://{parsed.netloc}/",
            chapter_number=parse_chapter_number(clean_url),
            pages=[ExtractedPage(index=1, url=clean_url)],
        )

    # 2. MangaDex official API
    md_match = re.search(
        r"mangadex\.org/chapter/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        clean_url,
        re.IGNORECASE,
    )
    if md_match:
        return _extract_mangadex_chapter(clean_url, md_match.group(1))

    # 3. Generic HTML scan
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    try:
        with httpx.Client(timeout=25.0, follow_redirects=True, headers=DEFAULT_HEADERS) as client:
            resp = client.get(clean_url)
    except httpx.HTTPError as exc:
        raise ExtractionError(f"Erreur réseau lors de l'accès au site : {exc}") from exc

    body_lower = resp.text[:8000].lower()
    if resp.status_code in (403, 503) or any(marker in body_lower for marker in BLOCK_MARKERS):
        raise ExtractionError(
            "Ce site est protégé par un pare-feu anti-bot ou un CAPTCHA. "
            "Utilisez l'onglet « Importer des planches (Temporaire) » pour traduire vos images directement sans stockage.",
            blocked=True,
        )

    if resp.status_code >= 400:
        raise ExtractionError(f"Le site a répondu avec une erreur HTTP {resp.status_code}.")

    soup = BeautifulSoup(resp.text, "html.parser")

    # Extract title
    og_title = soup.find("meta", property="og:title")
    h1 = soup.find("h1")
    raw_title = (
        (og_title.get("content") if og_title and og_title.get("content") else None)
        or (h1.get_text(strip=True) if h1 else None)
        or (soup.title.get_text(strip=True) if soup.title else None)
        or host
    )
    title = re.sub(r"\s+", " ", raw_title).strip()[:250]

    # Try prioritized reader containers first
    found_urls: List[str] = []
    seen = set()

    for selector in CHAPTER_CONTAINER_SELECTORS:
        containers = soup.select(selector)
        if not containers:
            continue
        candidate_urls: List[str] = []
        for container in containers:
            for img in container.find_all("img"):
                src = _pick_image_src(img, str(resp.url))
                if src and _is_likely_manga_image(src, img) and src not in seen:
                    seen.add(src)
                    candidate_urls.append(src)
        if len(candidate_urls) >= 2:
            found_urls = candidate_urls
            break
        elif candidate_urls and not found_urls:
            found_urls = candidate_urls

    # Fallback 1: all <img> on page
    if len(found_urls) < 2:
        for img in soup.find_all("img"):
            src = _pick_image_src(img, str(resp.url))
            if src and _is_likely_manga_image(src, img) and src not in seen:
                seen.add(src)
                found_urls.append(src)

    # Fallback 2: image URLs embedded in JS reader configs (e.g. MangaStream ts_reader)
    if len(found_urls) < 2:
        script_urls = _extract_images_from_scripts(resp.text, str(resp.url))
        if len(script_urls) > len(found_urls):
            found_urls = script_urls

    if not found_urls:
        raise ExtractionError(
            "Aucune planche de manga détectée sur cette page (le site charge probablement ses images via JavaScript). "
            "Essayez un autre lien ou utilisez l'onglet « Importer des planches (Temporaire) ».",
            blocked=True,
        )

    # Keep only images belonging to the dominant chapter folder/prefix when >= 3 images share it
    # (filters out recommended manga covers, sidebar banners, and site promo strips!)
    if len(found_urls) >= 4:
        prefix_groups: dict[str, List[str]] = {}
        for u in found_urls:
            p = urlparse(u)
            dir_path = p.path.rsplit("/", 1)[0] if "/" in p.path else ""
            key = f"{p.netloc}{dir_path}"
            prefix_groups.setdefault(key, []).append(u)
        dominant_key, dominant_urls = max(prefix_groups.items(), key=lambda kv: len(kv[1]))
        if len(dominant_urls) >= 3 and len(dominant_urls) >= len(found_urls) * 0.5:
            found_urls = dominant_urls

    # Safety cap to avoid accidental scraping of huge non-chapter galleries
    found_urls = found_urls[:150]
    chapter_num = parse_chapter_number(f"{title} {clean_url}")
    prev_url, next_url = _detect_prev_next_links(soup, str(resp.url), chapter_num)

    return ExtractedChapter(
        title=title,
        source_url=clean_url,
        source_site=host,
        referer=referer,
        chapter_number=chapter_num,
        pages=[ExtractedPage(index=i + 1, url=u) for i, u in enumerate(found_urls)],
        next_chapter_url=next_url,
        prev_chapter_url=prev_url,
    )


def _build_numeric_neighbor_url(current_url: str, chapter_num: int, delta: int) -> Optional[str]:
    """Derive a numeric next/prev chapter URL when the path clearly encodes the chapter number."""
    target = chapter_num + delta
    if target < 1:
        return None
    patterns = [
        (rf"((?:/(?:chapter|chapitre|chap|ch|episode|ep))[-_/]){chapter_num}(?=/|$|\?|#)", rf"\g<1>{target}"),
        (rf"([?&](?:chapter|ch|ep)=){chapter_num}(?=&|$)", rf"\g<1>{target}"),
    ]
    for pat, repl in patterns:
        updated, count = re.subn(pat, repl, current_url, count=1, flags=re.IGNORECASE)
        if count == 1 and updated != current_url:
            return updated
    return None


def _detect_prev_next_links(soup: BeautifulSoup, current_url: str, chapter_num: Optional[int]) -> tuple[Optional[str], Optional[str]]:
    """Detect real Previous/Next chapter links from page HTML, with smart numeric URL fallback."""
    cur_parsed = urlparse(current_url)
    cur_host = (cur_parsed.hostname or "").lower()
    prev_url: Optional[str] = None
    next_url: Optional[str] = None

    next_re = re.compile(r"\b(next|suivant|chapitre\s+suivant|ch\.?\s*suiv)\b", re.IGNORECASE)
    prev_re = re.compile(r"\b(prev|previous|précédent|precedent|chapitre\s+précédent)\b", re.IGNORECASE)

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            continue
        abs_url = urljoin(current_url, href)
        p = urlparse(abs_url)
        if p.scheme not in ("http", "https") or (p.hostname or "").lower() != cur_host:
            continue
        if abs_url.rstrip("/") == current_url.rstrip("/"):
            continue

        rel_vals = " ".join(a.get("rel") or []) if isinstance(a.get("rel"), list) else str(a.get("rel") or "")
        cls_vals = " ".join(a.get("class") or []) if isinstance(a.get("class"), list) else str(a.get("class") or "")
        label = f"{rel_vals} {cls_vals} {a.get('aria-label') or ''} {a.get('title') or ''} {a.get_text(' ', strip=True)}"

        if next_url is None and ("next" in rel_vals.lower() or next_re.search(label)):
            next_url = abs_url
        elif prev_url is None and ("prev" in rel_vals.lower() or prev_re.search(label)):
            prev_url = abs_url
        if next_url and prev_url:
            break

    if chapter_num is not None:
        if next_url is None:
            next_url = _build_numeric_neighbor_url(current_url, chapter_num, +1)
        if prev_url is None:
            prev_url = _build_numeric_neighbor_url(current_url, chapter_num, -1)

    return prev_url, next_url


def fetch_image_bytes(image_url: str, referer: Optional[str] = None, max_bytes: int = 15 * 1024 * 1024) -> bytes:
    """Transiently fetch a single manga page into RAM (never written to disk)."""
    clean_url = validate_public_url(image_url)
    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
    if referer:
        headers["Referer"] = referer

    with httpx.Client(timeout=25.0, follow_redirects=True, headers=headers) as client:
        with client.stream("GET", clean_url) as resp:
            if resp.status_code >= 400:
                raise ExtractionError(f"Impossible de charger l'image (HTTP {resp.status_code}).")
            chunks = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ExtractionError("Image trop volumineuse (> 15 Mo).")
                chunks.append(chunk)
            return b"".join(chunks)
