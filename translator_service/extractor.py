"""
Multi-site chapter image extractor with SSRF protection.
Extracts ordered manga/webtoon page image URLs without storing any images permanently.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import ipaddress
import re
import socket
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpcore
import httpx
from bs4 import BeautifulSoup

MAX_REDIRECTS = 5
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}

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

# Markers indicating an active anti-bot / JS-only gate (we never bypass these; we report cleanly)
BLOCK_MARKERS = (
    "cf-browser-verification",
    "/cdn-cgi/challenge-platform/h/",
    "just a moment...",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "ddos-guard",
    "hcaptcha",
    "g-recaptcha",
)


def is_antibot_blocked_response(status_code: int, body: str, *, check_limit: int = 8000) -> bool:
    """
    Detect active anti-bot / CAPTCHA interstitials while ignoring Cloudflare's passive
    `/cdn-cgi/challenge-platform/scripts/jsd/main.js` beacon embedded in valid HTTP 200 pages.
    """
    if status_code in (403, 503):
        return True
    head = (body or "")[:check_limit].lower()
    return any(marker in head for marker in BLOCK_MARKERS)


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
    series_title_hint: Optional[str] = None
    series_page_url: Optional[str] = None


def _is_forbidden_ip(ip_str: str) -> bool:
    """Return True if an IPv4/IPv6 address is non-public (loopback, private, link-local, metadata, CGNAT, etc.)."""
    ip_obj = ipaddress.ip_address(ip_str)
    candidates = [ip_obj]
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        candidates.append(mapped)
    for addr in candidates:
        if (
            not addr.is_global
            or addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            return True
    return False


def resolve_public_ips(hostname: str, port: int) -> List[str]:
    """Resolve hostname and ensure every returned IP address is strictly public."""
    clean_host = (hostname or "").strip().strip("[]")
    if not clean_host:
        raise ExtractionError("Nom d'hôte manquant dans l'URL.")

    lowered = clean_host.lower().rstrip(".")
    if (
        lowered in ("localhost", "localhost.localdomain")
        or lowered.endswith(".localhost")
        or lowered.endswith(".local")
        or lowered.endswith(".internal")
    ):
        raise ExtractionError("Accès aux adresses locales interdit.")

    # Direct IP literal check before DNS lookup
    try:
        ipaddress.ip_address(clean_host)
    except ValueError:
        pass
    else:
        if _is_forbidden_ip(clean_host):
            raise ExtractionError("Accès aux réseaux privés/internes interdit.")
        return [clean_host]

    try:
        addr_info = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ExtractionError(f"Impossible de résoudre le domaine « {clean_host} ».") from exc

    resolved_ips: List[str] = []
    for _, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        if _is_forbidden_ip(ip_str):
            raise ExtractionError("Accès aux réseaux privés/internes interdit.")
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise ExtractionError(f"Aucune adresse publique trouvée pour « {clean_host} ».")
    return resolved_ips


def validate_public_url(url: str) -> str:
    """Validate URL scheme and block private/local network addresses (SSRF protection)."""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ExtractionError("URL invalide. Utilisez un lien commençant par http:// ou https://.")

    hostname = parsed.hostname
    if not hostname:
        raise ExtractionError("Nom d'hôte manquant dans l'URL.")

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ExtractionError("Port invalide dans l'URL.") from exc

    resolve_public_ips(hostname, port)
    return url


class _SafePublicNetworkBackend(httpcore.SyncBackend):
    """
    DNS-rebinding-proof network backend: resolves DNS once, validates every IP against SSRF rules,
    and connects the TCP socket directly to the validated IP while preserving TLS SNI & Host headers.
    """

    def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
        validated_ips = resolve_public_ips(host, port)
        last_exc: Optional[Exception] = None
        for ip_str in validated_ips:
            try:
                return super().connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise ExtractionError(f"Connexion impossible vers « {host} ».")


class _SafePublicHTTPTransport(httpx.HTTPTransport):
    """HTTP transport with `trust_env=False` and DNS-rebinding-proof socket connections."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["trust_env"] = False
        super().__init__(*args, **kwargs)
        self._pool._network_backend = _SafePublicNetworkBackend()


def _create_safe_http_client(timeout: float = 25.0, headers: Optional[dict] = None) -> httpx.Client:
    """Create an HTTP client that never follows unchecked redirects and blocks private IPs at connect time."""
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        headers=headers or DEFAULT_HEADERS,
        limits=httpx.Limits(max_keepalive_connections=20, max_connections=40, keepalive_expiry=45.0),
        transport=_SafePublicHTTPTransport(),
    )


_IMAGE_CLIENT_LOCK = threading.Lock()
_SHARED_IMAGE_CLIENT: Optional[httpx.Client] = None


def _get_shared_safe_image_client() -> httpx.Client:
    """
    Persistent Keep-Alive HTTP/TLS pool for page image downloads (saves 20-50 TCP+TLS handshakes
    per chapter while still enforcing `_SafePublicNetworkBackend` IP-pinned SSRF protection on connect).
    """
    global _SHARED_IMAGE_CLIENT
    if _SHARED_IMAGE_CLIENT is not None and not _SHARED_IMAGE_CLIENT.is_closed:
        return _SHARED_IMAGE_CLIENT
    with _IMAGE_CLIENT_LOCK:
        if _SHARED_IMAGE_CLIENT is None or _SHARED_IMAGE_CLIENT.is_closed:
            _SHARED_IMAGE_CLIENT = _create_safe_http_client(timeout=25.0, headers=DEFAULT_HEADERS)
        return _SHARED_IMAGE_CLIENT


def _safe_get(
    client: httpx.Client,
    url: str,
    *,
    params: Optional[dict] = None,
    timeout: Optional[float] = None,
    max_redirects: int = MAX_REDIRECTS,
) -> httpx.Response:
    """Perform a GET request while validating every HTTP redirect hop against SSRF."""
    current_url = validate_public_url(url)
    current_params = params
    for _ in range(max_redirects + 1):
        req_kwargs = {}
        if current_params is not None:
            req_kwargs["params"] = current_params
        if timeout is not None:
            req_kwargs["timeout"] = timeout
        resp = client.get(current_url, **req_kwargs)
        if resp.status_code in REDIRECT_STATUS_CODES:
            location = (resp.headers.get("location") or "").strip()
            if not location:
                return resp
            current_url = validate_public_url(urljoin(str(resp.url), location))
            current_params = None  # Query params belong only to the initial request URL
            continue
        return resp
    raise ExtractionError("Trop de redirections HTTP sur ce lien.")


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
    with _create_safe_http_client(timeout=20.0, headers=DEFAULT_HEADERS) as client:
        meta_resp = _safe_get(client, f"https://api.mangadex.org/chapter/{chapter_id}?includes[]=manga")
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

        at_home_resp = _safe_get(client, f"https://api.mangadex.org/at-home/server/{chapter_id}")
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
                feed_resp = _safe_get(
                    client,
                    f"https://api.mangadex.org/manga/{manga_id}/feed",
                    params=params,
                    timeout=6.0,
                )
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
            series_title_hint=manga_title[:200] if manga_title else None,
            series_page_url=f"https://mangadex.org/title/{manga_id}" if manga_id else None,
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

    # 2b. Dedicated scan source connectors (AniVerse FR, Asura Scans EN, ...)
    from .sources import find_source_for_url

    dedicated_source = find_source_for_url(clean_url)
    if dedicated_source is not None and dedicated_source.is_chapter_url(clean_url):
        return dedicated_source.get_chapter_pages(clean_url)

    # 3. Generic HTML scan
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    try:
        with _create_safe_http_client(timeout=25.0, headers=DEFAULT_HEADERS) as client:
            resp = _safe_get(client, clean_url)
    except httpx.HTTPError as exc:
        raise ExtractionError(f"Erreur réseau lors de l'accès au site : {exc}") from exc

    if is_antibot_blocked_response(resp.status_code, resp.text, check_limit=8000):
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
    series_hint, series_url = _detect_series_breadcrumb_and_url(soup, str(resp.url))

    return ExtractedChapter(
        title=title,
        source_url=clean_url,
        source_site=host,
        referer=referer,
        chapter_number=chapter_num,
        pages=[ExtractedPage(index=i + 1, url=u) for i, u in enumerate(found_urls)],
        next_chapter_url=next_url,
        prev_chapter_url=prev_url,
        series_title_hint=series_hint,
        series_page_url=series_url,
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


_GENERIC_CRUMB_LABELS = {
    "home", "accueil", "manga", "mangas", "manhwa", "manhwas", "manhua", "webtoon",
    "webtoons", "comic", "comics", "series", "catalog", "catalogue", "all", "list",
}

_KNOWN_GENRES = {
    "Action", "Adventure", "Comedy", "Drama", "Ecchi", "Fantasy", "Horror",
    "Mahou Shoujo", "Mecha", "Music", "Mystery", "Psychological", "Romance",
    "Sci-Fi", "Slice of Life", "Sports", "Supernatural", "Thriller",
    "Martial Arts", "Murim", "Reincarnation", "Regression", "System", "Isekai",
    "Historical", "School Life", "Shounen", "Seinen", "Shoujo", "Josei",
}


def derive_parent_series_url(chapter_url: str) -> Optional[str]:
    """Derive parent series page URL from a chapter URL when structured like /comics/<slug>/chapter/<n>."""
    if not chapter_url:
        return None
    parsed = urlparse(chapter_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    m = re.match(
        r"^/(?:(?:en|fr)/)?((?:comics?|series|manga|manhwa|manhua|webtoons?|titles?)/[^/?#]+)/(?:chapter|chapitre|chap|ch|episode|ep)[-_/]?\d",
        parsed.path,
        flags=re.IGNORECASE,
    )
    if m:
        return f"{parsed.scheme}://{parsed.netloc}/{m.group(1)}"
    return None


def _detect_series_breadcrumb_and_url(soup: BeautifulSoup, current_url: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract clean parent series title and series page URL from JSON-LD, HTML breadcrumbs, or URL hierarchy."""
    cur_parsed = urlparse(current_url)
    cur_host = (cur_parsed.hostname or "").lower()
    derived_parent = derive_parent_series_url(current_url)

    # 1. JSON-LD BreadcrumbList
    for script in soup.find_all("script", type="application/ld+json"):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json or "BreadcrumbList" not in raw_json:
            continue
        try:
            parsed_json = json.loads(raw_json)
            nodes = parsed_json if isinstance(parsed_json, list) else [parsed_json]
            for node in nodes:
                if isinstance(node, dict) and "@graph" in node and isinstance(node["@graph"], list):
                    nodes.extend(node["@graph"])
            for node in nodes:
                if not isinstance(node, dict) or node.get("@type") != "BreadcrumbList":
                    continue
                elements = node.get("itemListElement") or []
                valid_crumbs = []
                for el in elements:
                    if not isinstance(el, dict):
                        continue
                    item_obj = el.get("item")
                    name = (
                        el.get("name")
                        or (item_obj.get("name") if isinstance(item_obj, dict) else None)
                        or ""
                    ).strip()
                    link = (
                        (item_obj if isinstance(item_obj, str) else None)
                        or (item_obj.get("@id") or item_obj.get("url") if isinstance(item_obj, dict) else None)
                        or ""
                    ).strip()
                    if not name or name.lower() in _GENERIC_CRUMB_LABELS:
                        continue
                    if re.search(r"\b(?:chapter|chapitre|ch\.?|ep\.?)\s*\d+\b", name, re.IGNORECASE):
                        continue
                    abs_link = urljoin(current_url, link) if link else None
                    valid_crumbs.append((name[:200], abs_link))
                if valid_crumbs:
                    best_name, best_link = valid_crumbs[-1]
                    return best_name, best_link or derived_parent
        except Exception:
            pass

    # 2. HTML breadcrumbs & parent series links
    selectors = [
        'nav[aria-label*="breadcrumb" i] a[href]',
        ".breadcrumb a[href]",
        ".c-breadcrumb a[href]",
        ".ts-breadcrumb a[href]",
        'ol[class*="breadcrumb" i] a[href]',
        'a[href*="/series/"]',
        'a[href*="/comics/"]',
        'a[href*="/manga/"]',
    ]
    for sel in selectors:
        for a in soup.select(sel):
            href = (a.get("href") or "").strip()
            text = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if not href or not text or len(text) < 2:
                continue
            if text.lower() in _GENERIC_CRUMB_LABELS:
                continue
            if re.search(r"^(?:chapter|chapitre|chap|ch|episode|ep)\.?\s*\d+", text, re.IGNORECASE):
                continue
            abs_url = urljoin(current_url, href)
            p = urlparse(abs_url)
            if (p.hostname or "").lower() != cur_host:
                continue
            if re.search(r"/(?:chapter|chapitre|chap|ch|episode|ep)(?:/|[-_]\d)", p.path, re.IGNORECASE):
                continue
            # Prefer links whose path is a parent prefix of the current chapter URL
            if cur_parsed.path.lower().startswith(p.path.rstrip("/").lower() + "/") or "breadcrumb" in sel:
                return text[:200], abs_url

    return None, derived_parent


def extract_series_metadata_from_url(url: str) -> Dict[str, Any]:
    """
    Fallback scraper for a scan site's parent series page (called at most once for brand-new series
    not yet indexed on AniList, MangaUpdates, or MangaDex).
    """
    clean_url = validate_public_url(url)
    try:
        with _create_safe_http_client(timeout=20.0, headers=DEFAULT_HEADERS) as client:
            resp = _safe_get(client, clean_url)
    except httpx.HTTPError as exc:
        raise ExtractionError(f"Erreur réseau lors de la lecture de la fiche série : {exc}") from exc

    if is_antibot_blocked_response(resp.status_code, resp.text, check_limit=6000):
        raise ExtractionError("Fiche série protégée par un pare-feu anti-bot.", blocked=True)
    if resp.status_code >= 400:
        raise ExtractionError(f"La fiche série a répondu avec HTTP {resp.status_code}.")

    soup = BeautifulSoup(resp.text, "html.parser")

    # 1. Title
    h1 = soup.find("h1")
    og_title = soup.find("meta", property="og:title")
    raw_title = (
        (h1.get_text(" ", strip=True) if h1 else None)
        or (og_title.get("content") if og_title and og_title.get("content") else None)
        or (soup.title.get_text(" ", strip=True) if soup.title else "")
    )
    title = re.sub(r"\s+", " ", raw_title or "").strip()
    title = re.sub(r"\s*[-–—|]\s*(?:Asura\s*Scans?|Flame\s*Comics?|Reaper\s*Scans?|Read\s+Online|MangaDex).*$", "", title, flags=re.IGNORECASE).strip()

    # 2. Cover image (og:image -> twitter:image -> series poster img)
    cover_url = ""
    for meta_sel in (
        ("property", "og:image"),
        ("name", "twitter:image"),
    ):
        tag = soup.find("meta", attrs={meta_sel[0]: meta_sel[1]})
        val = (tag.get("content") or "").strip() if tag else ""
        if val and not EXCLUDED_URL_PATTERNS.search(val):
            abs_img = urljoin(str(resp.url), val)
            if abs_img.startswith(("http://", "https://")):
                cover_url = abs_img
                break

    if not cover_url:
        for img_sel in (".summary_image img", ".thumb img", ".sertothumb img", 'img[alt*="cover" i]', "main img"):
            for img in soup.select(img_sel):
                src = _pick_image_src(img, str(resp.url))
                if src and not re.search(r"(logo|avatar|icon|favicon|banner|discord)", src, re.IGNORECASE):
                    cover_url = src
                    break
            if cover_url:
                break

    # 3. Synopsis
    synopsis = ""
    for sel in (".summary__content", '[itemprop="description"]', ".entry-content-single", ".manga-excerpt"):
        el = soup.select_one(sel)
        if el:
            txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if len(txt) >= 35:
                synopsis = txt[:1500]
                break
    if not synopsis:
        desc_meta = soup.find("meta", property="og:description") or soup.find("meta", attrs={"name": "description"})
        if desc_meta and desc_meta.get("content"):
            cand = re.sub(r"\s+", " ", desc_meta.get("content")).strip()
            if len(cand) >= 30 and not re.match(r"^read\s+.+\s+online\s+for\s+free", cand, re.IGNORECASE):
                synopsis = cand[:1500]

    # 4. Author & Alternative Titles (label/value pairs in Madara, MangaStream, Next.js grids)
    author = ""
    alt_titles: List[str] = []
    label_patterns_author = re.compile(r"^(?:author|authors|auteur|auteurs|artist|artiste|creator)s?\s*:?$", re.IGNORECASE)
    label_patterns_alt = re.compile(r"^(?:alternative|alt\s*name|alt\s*title|associated\s*names?|synonyms?|autre\s*titre)s?.*:?$", re.IGNORECASE)

    for el in soup.find_all(["dt", "th", "h3", "h4", "span", "div", "b", "strong"]):
        lbl = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if len(lbl) > 40:
            continue
        if not author and label_patterns_author.match(lbl):
            sib = el.find_next_sibling(["dd", "td", "span", "div", "p", "h3"])
            val = re.sub(r"\s+", " ", sib.get_text(" ", strip=True)).strip() if sib else ""
            if val and val.lower() not in {"_", "-", "n/a", "unknown", "updating"} and len(val) <= 120:
                author = val
        elif label_patterns_alt.match(lbl):
            sib = el.find_next_sibling(["dd", "td", "span", "div", "p", "h3"])
            val = re.sub(r"\s+", " ", sib.get_text(" ", strip=True)).strip() if sib else ""
            if val and len(val) <= 350:
                for part in re.split(r"[,;/|•]+", val):
                    p_clean = part.strip()
                    if len(p_clean) >= 2 and p_clean not in alt_titles:
                        alt_titles.append(p_clean)

    # 5. Genres
    genres: List[str] = []
    known_lower = {g.lower(): g for g in _KNOWN_GENRES}
    for a in soup.select('a[href*="genre" i], .genres-content a, .mgen a'):
        g_txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        canon = known_lower.get(g_txt.lower())
        if canon and canon not in genres:
            genres.append(canon)

    return {
        "title": title[:200],
        "alt_titles": alt_titles[:15],
        "cover_url": cover_url[:1000],
        "author": author[:200],
        "synopsis": synopsis,
        "genres": genres[:8],
    }


def fetch_image_bytes(image_url: str, referer: Optional[str] = None, max_bytes: int = 15 * 1024 * 1024) -> bytes:
    """Transiently fetch a single manga page into RAM with Keep-Alive connection pooling & per-redirect SSRF validation."""
    current_url = validate_public_url(image_url)
    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
    if referer:
        headers["Referer"] = referer

    client = _get_shared_safe_image_client()
    try:
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", current_url, headers=headers, timeout=25.0) as resp:
                if resp.status_code in REDIRECT_STATUS_CODES:
                    location = (resp.headers.get("location") or "").strip()
                    if not location:
                        raise ExtractionError("Redirection d'image invalide (en-tête Location manquant).")
                    current_url = validate_public_url(urljoin(str(resp.url), location))
                    continue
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
        raise ExtractionError("Trop de redirections HTTP lors du chargement de l'image.")
    except httpx.HTTPError as exc:
        raise ExtractionError(f"Erreur réseau lors du téléchargement de l'image : {exc}") from exc
