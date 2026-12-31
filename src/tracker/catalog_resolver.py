"""
Résolveur canonique multi-sources d'œuvres manga / manhwa / manhua / webtoon.

Entonnoir en 4 niveaux (exécuté uniquement à la création d'une série ou réparation d'une fiche incomplète) :
1. AniList GraphQL (`SEARCH_MATCH` + `synonyms` + cohérence du nombre de chapitres)
2. MangaUpdates API v1 + MangaDex Public API (`altTitles` des teams de scantrad) -> avec rebond automatique vers AniList
3. Arbitrage IA sans hallucination (Groq / Ollama optionnel, systématiquement re-vérifié par API)
4. Lecture de secours de la fiche série parente sur le site source (`/api/extract-series-meta` du worker)
"""
from __future__ import annotations

from decimal import Decimal
from difflib import SequenceMatcher
import hashlib
import html
import json
import logging
import os
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from django.conf import settings
from django.core.cache import cache

from .anilist import search_anilist_manga

logger = logging.getLogger(__name__)

MANGADEX_SEARCH_URL = "https://api.mangadex.org/manga"
MANGAUPDATES_SEARCH_URL = "https://api.mangaupdates.com/v1/series/search"
MANGAUPDATES_DETAIL_URL = "https://api.mangaupdates.com/v1/series"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

_STOPWORDS = {
    "the", "of", "a", "an", "to", "in", "on", "at", "for", "by", "with", "from",
    "and", "or", "is", "my", "i", "as", "le", "la", "les", "un", "une", "de", "du", "des",
    "manga", "manhwa", "manhua", "webtoon", "comic", "comics", "novel", "series",
}

_PLACEHOLDER_TITLES = {
    "test", "test manga", "test manhwa", "test series", "demo", "sample", "untitled",
}


def normalize_match_text(text: str) -> str:
    """
    Normalise un titre pour comparaison multilingue :
    - retire les accents latins tout en préservant les caractères Hangul / Kanji / Kana
    - remplace la ponctuation par des espaces simples.
    """
    if not text:
        return ""
    nfkc = unicodedata.normalize("NFKC", str(text)).lower()
    out_chars: List[str] = []
    for ch in nfkc:
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N")):
            # Décomposer uniquement les lettres latines accentuées (ex: é -> e) sans casser le Hangul (가 -> ㄱㅏ)
            if "LATIN" in unicodedata.name(ch, ""):
                base = "".join(c for c in unicodedata.normalize("NFD", ch) if not unicodedata.combining(c))
                out_chars.append(base)
            else:
                out_chars.append(ch)
        else:
            out_chars.append(" ")
    return re.sub(r"\s+", " ", "".join(out_chars)).strip()


def _significant_tokens(norm_text: str) -> List[str]:
    tokens = [t for t in norm_text.split() if len(t) >= 2 and t not in _STOPWORDS]
    return tokens or norm_text.split()


def score_title_similarity(query: str, candidate: str) -> float:
    """Score hybride [0..1] combinant égalité exacte, inclusion, Jaccard de tokens significatifs et SequenceMatcher."""
    nq = normalize_match_text(query)
    nc = normalize_match_text(candidate)
    if not nq or not nc:
        return 0.0
    if nq == nc:
        return 1.0

    seq_ratio = SequenceMatcher(None, nq, nc).ratio()

    tq = set(_significant_tokens(nq))
    tc = set(_significant_tokens(nc))
    if tq and tc:
        inter = len(tq & tc)
        union = len(tq | tc)
        jaccard = inter / union
        coverage = inter / min(len(tq), len(tc))
    else:
        jaccard = 0.0
        coverage = 0.0

    # Sous-chaîne propre (ex: titre court inclus dans titre long avec sous-titre)
    containment = 0.0
    if len(nq) >= 6 and len(nc) >= 6 and (nq in nc or nc in nq):
        shorter, longer = (nq, nc) if len(nq) <= len(nc) else (nc, nq)
        if len(tq) >= 2 and len(tc) >= 2:
            containment = max(0.84, min(0.95, 0.78 + 0.22 * (len(shorter) / len(longer))))

    hybrid = 0.52 * seq_ratio + 0.33 * jaccard + 0.15 * coverage
    return min(1.0, max(seq_ratio * 0.96, hybrid, containment))


def score_media_candidate(
    queries: Iterable[str],
    media: Dict[str, Any],
    chapter_number: Optional[Decimal] = None,
) -> float:
    """Évalue un candidat API contre toutes les variantes connues du titre + cohérence du numéro de chapitre."""
    candidate_titles: List[str] = []
    for key in ("title", "alt_title", "hit_title"):
        val = (media.get(key) or "").strip()
        if val:
            candidate_titles.append(val)
    for extra in (media.get("all_titles") or []):
        if extra and str(extra).strip():
            candidate_titles.append(str(extra).strip())

    best = 0.0
    for q in queries:
        if not q:
            continue
        for ct in candidate_titles:
            s = score_title_similarity(q, ct)
            if s > best:
                best = s
                if best >= 0.999:
                    break

    if best <= 0.0:
        return 0.0

    # Garde-fou logique sur le nombre de chapitres
    total_ch = media.get("total_chapters")
    status = str(media.get("anilist_status") or media.get("status") or "").upper()
    if chapter_number is not None and chapter_number > 0 and total_ch:
        try:
            total_val = float(total_ch)
            cur_val = float(chapter_number)
            if status in ("FINISHED", "COMPLETED", "CANCELLED") and total_val + 3 < cur_val * 0.8:
                best = max(0.0, best - 0.35)
            elif total_val >= cur_val:
                best = min(1.0, best + 0.02)
        except (TypeError, ValueError):
            pass

    # Léger bonus à qualité égale si couverture et auteur sont présents
    if media.get("cover_url") and media.get("author"):
        best = min(1.0, best + 0.01)

    return round(best, 4)


def derive_parent_series_url_from_chapter(chapter_url: str) -> str:
    if not chapter_url:
        return ""
    parsed = urlparse(chapter_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    m = re.match(
        r"^/(?:(?:en|fr)/)?((?:comics?|series|manga|manhwa|manhua|webtoons?|titles?)/[^/?#]+)/(?:chapter|chapitre|chap|ch|episode|ep)[-_/]?\d",
        parsed.path,
        flags=re.IGNORECASE,
    )
    if m:
        return f"{parsed.scheme}://{parsed.netloc}/{m.group(1)}"
    return ""


def search_mangadex_manga(query: str, limit: int = 8) -> List[Dict[str, Any]]:
    """Recherche publique gratuite sur MangaDex (riche en `altTitles` multilingues + couvertures HD)."""
    q = (query or "").strip()
    if len(q) < 2:
        return []

    cache_key = "md_search_v1:" + hashlib.md5(f"{q.lower()}:{limit}".encode("utf-8")).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        with httpx.Client(timeout=6.5) as client:
            resp = client.get(
                MANGADEX_SEARCH_URL,
                params={
                    "title": q,
                    "limit": limit,
                    "includes[]": ["cover_art", "author", "artist"],
                    "contentRating[]": ["safe", "suggestive"],
                    "order[relevance]": "desc",
                },
                headers={"Accept": "application/json", "User-Agent": "MangaTrack/1.0"},
            )
            resp.raise_for_status()
            items = resp.json().get("data") or []
    except Exception as exc:
        logger.debug("MangaDex search failed for %r: %s", q, exc)
        return []

    results: List[Dict[str, Any]] = []
    for item in items:
        mid = item.get("id")
        attrs = item.get("attributes") or {}
        if not mid:
            continue

        title_map = attrs.get("title") or {}
        primary_title = (
            title_map.get("en")
            or title_map.get("fr")
            or title_map.get("ja-ro")
            or title_map.get("ko-ro")
            or next(iter(title_map.values()), "")
        ).strip()
        if not primary_title:
            continue

        all_titles: List[str] = []
        seen = set()
        for t in title_map.values():
            ts = str(t or "").strip()
            if ts and ts.lower() not in seen:
                seen.add(ts.lower())
                all_titles.append(ts)
        for alt_dict in (attrs.get("altTitles") or []):
            if isinstance(alt_dict, dict):
                for t in alt_dict.values():
                    ts = str(t or "").strip()
                    if ts and ts.lower() not in seen:
                        seen.add(ts.lower())
                        all_titles.append(ts)

        desc_map = attrs.get("description") or {}
        raw_desc = desc_map.get("fr") or desc_map.get("en") or next(iter(desc_map.values()), "")
        clean_desc = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(raw_desc or "")).strip()[:1500]

        orig_lang = (attrs.get("originalLanguage") or "").lower()
        if orig_lang == "ko":
            s_type = "manhwa"
        elif orig_lang.startswith("zh"):
            s_type = "manhua"
        else:
            s_type = "manga"

        cover_url = ""
        authors: List[str] = []
        for rel in (item.get("relationships") or []):
            rtype = rel.get("type")
            rattrs = rel.get("attributes") or {}
            if rtype == "cover_art" and not cover_url:
                fname = rattrs.get("fileName")
                if fname:
                    cover_url = f"https://uploads.mangadex.org/covers/{mid}/{fname}.512.jpg"
            elif rtype in ("author", "artist"):
                aname = (rattrs.get("name") or "").strip()
                if aname and aname not in authors:
                    authors.append(aname)

        genres: List[str] = []
        for tag in (attrs.get("tags") or []):
            tattrs = tag.get("attributes") or {}
            if tattrs.get("group") in ("genre", "theme"):
                gname = ((tattrs.get("name") or {}).get("en") or "").strip()
                if gname and gname not in genres:
                    genres.append(gname)

        total_ch = None
        last_ch = attrs.get("lastChapter")
        if last_ch and str(last_ch).isdigit():
            val = int(last_ch)
            if 0 < val < 50000:
                total_ch = val

        results.append({
            "source": "mangadex",
            "anilist_id": None,
            "title": primary_title[:200],
            "alt_title": all_titles[1] if len(all_titles) > 1 else "",
            "all_titles": all_titles[:35],
            "series_type": s_type,
            "author": ", ".join(authors[:2])[:200],
            "total_chapters": total_ch,
            "cover_url": cover_url,
            "banner_url": "",
            "synopsis": clean_desc,
            "genres": genres[:8],
            "status": attrs.get("status") or "",
        })

    cache.set(cache_key, results, timeout=600)
    return results


def _enrich_mangaupdates_detail(series_id: int) -> Dict[str, Any]:
    """Récupère les auteurs et tous les titres associés (`associated`) d'une fiche MangaUpdates."""
    cache_key = f"mu_detail_v1:{series_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        with httpx.Client(timeout=5.5) as client:
            resp = client.get(
                f"{MANGAUPDATES_DETAIL_URL}/{series_id}",
                headers={"Accept": "application/json", "User-Agent": "MangaTrack/1.0"},
            )
            resp.raise_for_status()
            data = resp.json() or {}
            cache.set(cache_key, data, timeout=1800)
            return data
    except Exception as exc:
        logger.debug("MangaUpdates detail failed for %s: %s", series_id, exc)
        return {}


def search_mangaupdates_manga(query: str, limit: int = 6) -> List[Dict[str, Any]]:
    """
    Recherche publique gratuite sur MangaUpdates API v1 (base de référence mondiale des alias de scantrad).
    """
    q = (query or "").strip()
    if len(q) < 2:
        return []

    cache_key = "mu_search_v1:" + hashlib.md5(f"{q.lower()}:{limit}".encode("utf-8")).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        with httpx.Client(timeout=6.5) as client:
            resp = client.post(
                MANGAUPDATES_SEARCH_URL,
                json={"search": q, "perpage": limit},
                headers={"Accept": "application/json", "User-Agent": "MangaTrack/1.0"},
            )
            resp.raise_for_status()
            rows = resp.json().get("results") or []
    except Exception as exc:
        logger.debug("MangaUpdates search failed for %r: %s", q, exc)
        return []

    results: List[Dict[str, Any]] = []
    for idx, row in enumerate(rows):
        rec = row.get("record") or {}
        sid = rec.get("series_id")
        raw_title = html.unescape(str(rec.get("title") or "")).strip()
        hit_title = html.unescape(str(row.get("hit_title") or "")).strip()
        if not raw_title:
            continue

        all_titles = [raw_title]
        if hit_title and hit_title.lower() != raw_title.lower():
            all_titles.append(hit_title)

        authors: List[str] = []
        # Enrichir les 2 meilleurs résultats avec /v1/series/{id} pour récupérer auteurs + tous les `associated` titles
        if sid and idx < 2:
            detail = _enrich_mangaupdates_detail(sid)
            for assoc in (detail.get("associated") or []):
                at = html.unescape(str((assoc or {}).get("title") or "")).strip()
                if at and all(at.lower() != x.lower() for x in all_titles):
                    all_titles.append(at)
            for auth in (detail.get("authors") or []):
                aname = html.unescape(str((auth or {}).get("name") or "")).strip()
                if aname and aname not in authors:
                    authors.append(aname)
            if not rec.get("description") and detail.get("description"):
                rec["description"] = detail.get("description")

        mu_type = str(rec.get("type") or "").lower()
        if "manhwa" in mu_type:
            s_type = "manhwa"
        elif "manhua" in mu_type:
            s_type = "manhua"
        elif "novel" in mu_type:
            s_type = "novel"
        else:
            s_type = "manga"

        img_url = (((rec.get("image") or {}).get("url") or {}).get("original") or "").strip()
        raw_desc = html.unescape(re.sub(r"<[^>]+>", " ", str(rec.get("description") or "")))
        clean_desc = re.sub(r"\s+", " ", raw_desc).strip()[:1500]
        genres = [
            str(g.get("genre")).strip()
            for g in (rec.get("genres") or [])
            if isinstance(g, dict) and g.get("genre")
        ][:8]

        results.append({
            "source": "mangaupdates",
            "mu_series_id": sid,
            "anilist_id": None,
            "title": raw_title[:200],
            "hit_title": hit_title[:200],
            "alt_title": hit_title if (hit_title and hit_title.lower() != raw_title.lower()) else (all_titles[1] if len(all_titles) > 1 else ""),
            "all_titles": all_titles[:35],
            "series_type": s_type,
            "author": ", ".join(authors[:2])[:200],
            "total_chapters": None,
            "cover_url": img_url,
            "banner_url": "",
            "synopsis": clean_desc,
            "genres": genres,
            "status": "",
        })

    cache.set(cache_key, results, timeout=600)
    return results


def _rebound_to_anilist(
    bridged_media: Dict[str, Any],
    original_queries: List[str],
    chapter_number: Optional[Decimal],
    anilist_fn=None,
) -> Dict[str, Any]:
    """
    Lorsqu'une œuvre est identifiée via MangaUpdates ou MangaDex, tente un rebond sur AniList
    avec ses vrais titres officiels / romaji pour récupérer `anilist_id` et `banner_url`.
    Fusionne les champs manquants sans jamais perdre la couverture ou l'auteur déjà trouvés.
    """
    search_al = anilist_fn or search_anilist_manga
    probe_titles: List[str] = []
    for t in [bridged_media.get("title", ""), *(bridged_media.get("all_titles") or [])[:4]]:
        ts = str(t or "").strip()
        if len(ts) >= 2 and all(ts.lower() != p.lower() for p in probe_titles):
            probe_titles.append(ts)

    combined_queries = list(dict.fromkeys([*probe_titles, *original_queries]))
    best_al: Optional[Dict[str, Any]] = None
    best_score = 0.0

    for probe in probe_titles[:3]:
        for item in search_al(probe, per_page=6):
            sc = score_media_candidate(combined_queries, item, chapter_number=chapter_number)
            if sc > best_score:
                best_score = sc
                best_al = item
        if best_score >= 0.90:
            break

    if best_al and best_score >= 0.82:
        merged = dict(best_al)
        if not merged.get("cover_url") and bridged_media.get("cover_url"):
            merged["cover_url"] = bridged_media["cover_url"]
        if not merged.get("author") and bridged_media.get("author"):
            merged["author"] = bridged_media["author"]
        if not merged.get("synopsis") and bridged_media.get("synopsis"):
            merged["synopsis"] = bridged_media["synopsis"]
        if not merged.get("genres") and bridged_media.get("genres"):
            merged["genres"] = bridged_media["genres"]
        return merged

    return bridged_media


def _ask_llm_for_canonical_titles(
    clean_title: str,
    source_url: str,
    candidates: List[Dict[str, Any]],
) -> Tuple[Optional[int], List[str]]:
    """
    Arbitrage IA léger (Groq ou Ollama local) déclenché uniquement sur les titres ambigus.
    Retourne `(selected_candidate_index, suggested_official_titles)` ; toute suggestion est vérifiée par API.
    """
    api_key = (os.getenv("GROQ_API_KEY") or getattr(settings, "GROQ_API_KEY", "") or "").strip()
    ollama_url = (os.getenv("OLLAMA_URL") or "").strip().rstrip("/")
    if not api_key and not ollama_url:
        return None, []

    cand_lines = []
    for i, c in enumerate(candidates[:8]):
        syns = ", ".join((c.get("all_titles") or [])[:4])
        cand_lines.append(f"{i}: title={c.get('title')!r} | aliases=[{syns}] | type={c.get('series_type')}")

    prompt = (
        "You are a manga/manhwa/manhua catalog resolver.\n"
        f"Scanlation title: {clean_title!r}\n"
        f"Source URL: {source_url!r}\n"
        "Candidates:\n" + ("\n".join(cand_lines) if cand_lines else "(none)") + "\n\n"
        "Return strict JSON ONLY with keys:\n"
        '- "selected_index": integer index of the exact matching work from Candidates, or null if none matches.\n'
        '- "official_titles": array of up to 3 known official English, Korean Romaji, Hangul, or Japanese titles for this work.'
    )

    raw_content = ""
    try:
        if api_key:
            model = os.getenv("GROQ_RESOLVER_MODEL", "llama-3.3-70b-versatile")
            with httpx.Client(timeout=7.0) as client:
                resp = client.post(
                    GROQ_CHAT_URL,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "temperature": 0.0,
                        "max_completion_tokens": 220,
                        "response_format": {"type": "json_object"},
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
                if resp.status_code == 200:
                    raw_content = (((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        elif ollama_url:
            model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
            with httpx.Client(timeout=8.0) as client:
                resp = client.post(
                    f"{ollama_url}/api/generate",
                    json={"model": model, "prompt": prompt, "stream": False, "format": "json"},
                )
                if resp.status_code == 200:
                    raw_content = resp.json().get("response") or ""
    except Exception as exc:
        logger.debug("LLM catalog arbitration skipped: %s", exc)
        return None, []

    if not raw_content:
        return None, []

    try:
        parsed = json.loads(raw_content)
        sel = parsed.get("selected_index")
        sel_idx = int(sel) if isinstance(sel, int) and 0 <= sel < len(candidates[:8]) else None
        titles = [
            str(t).strip()
            for t in (parsed.get("official_titles") or [])
            if isinstance(t, str) and len(t.strip()) >= 2
        ][:3]
        return sel_idx, titles
    except Exception:
        return None, []


def _fetch_parent_series_page_meta(series_page_url: str) -> Optional[Dict[str, Any]]:
    """Appelle `translator_service` `/api/extract-series-meta` pour lire la fiche série du site de scan."""
    if not series_page_url:
        return None
    cache_key = "parent_series_meta_v1:" + hashlib.md5(series_page_url.encode("utf-8")).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return cached or None

    base = (
        os.getenv("TRANSLATOR_SERVICE_URL")
        or getattr(settings, "TRANSLATOR_SERVICE_URL", "http://127.0.0.1:8001")
    ).rstrip("/")

    headers: Dict[str, str] = {}
    try:
        from translator.worker_auth import build_worker_headers
        headers = build_worker_headers(subject="catalog-resolver")
    except Exception:
        pass

    try:
        with httpx.Client(timeout=12.0) as client:
            resp = client.post(
                f"{base}/api/extract-series-meta",
                json={"url": series_page_url},
                headers=headers or None,
            )
            if resp.status_code != 200:
                cache.set(cache_key, {}, timeout=900)
                return None
            data = resp.json() or {}
            cache.set(cache_key, data, timeout=3600)
            return data
    except Exception as exc:
        logger.debug("Parent series page fallback failed for %s: %s", series_page_url, exc)
        return None


def resolve_series_metadata(
    clean_title: str,
    *,
    source_url: str = "",
    series_title_hint: str = "",
    series_page_url: str = "",
    chapter_number: Optional[Decimal] = None,
    inferred_type: str = "manhwa",
    anilist_search_fn=None,
) -> Optional[Dict[str, Any]]:
    """
    Résout la fiche canonique complète d'une œuvre (vrai titre, auteur, couverture, bannière, synopsis, genres).
    Retourne un dictionnaire normalisé ou `None` si aucune source n'a pu enrichir le titre.
    """
    search_al = anilist_search_fn or search_anilist_manga
    queries: List[str] = []
    for candidate_q in (series_title_hint, clean_title):
        cq = (candidate_q or "").strip()
        if (
            len(cq) >= 2
            and normalize_match_text(cq) not in _PLACEHOLDER_TITLES
            and all(cq.lower() != x.lower() for x in queries)
        ):
            queries.append(cq)

    if not queries:
        return None

    all_candidates: List[Tuple[float, Dict[str, Any]]] = []

    # ------------------------------------------------------------------
    # ÉTAPE 1 : AniList GraphQL (SEARCH_MATCH + synonyms)
    # ------------------------------------------------------------------
    for q in queries:
        for item in search_al(q, per_page=8):
            sc = score_media_candidate(queries, item, chapter_number=chapter_number)
            all_candidates.append((sc, item))

    all_candidates.sort(key=lambda pair: pair[0], reverse=True)
    if all_candidates and all_candidates[0][0] >= 0.84:
        return all_candidates[0][1]

    # ------------------------------------------------------------------
    # ÉTAPE 2 : MangaUpdates API v1 + MangaDex Public API (+ rebond AniList)
    # ------------------------------------------------------------------
    external_hits: List[Tuple[float, Dict[str, Any]]] = []
    for q in queries[:2]:
        for mu_item in search_mangaupdates_manga(q, limit=5):
            sc = score_media_candidate(queries, mu_item, chapter_number=chapter_number)
            external_hits.append((sc, mu_item))
            all_candidates.append((sc, mu_item))
        for md_item in search_mangadex_manga(q, limit=6):
            sc = score_media_candidate(queries, md_item, chapter_number=chapter_number)
            external_hits.append((sc, md_item))
            all_candidates.append((sc, md_item))

    external_hits.sort(key=lambda pair: pair[0], reverse=True)
    if external_hits and external_hits[0][0] >= 0.82:
        return _rebound_to_anilist(external_hits[0][1], queries, chapter_number, anilist_fn=search_al)

    # ------------------------------------------------------------------
    # ÉTAPE 3 : Lecture de la fiche série parente (révèle alt_titles + cover de secours)
    # ------------------------------------------------------------------
    parent_url = (series_page_url or "").strip() or derive_parent_series_url_from_chapter(source_url)
    parent_meta = _fetch_parent_series_page_meta(parent_url) if parent_url else None
    if parent_meta:
        parent_queries: List[str] = []
        for pt in [parent_meta.get("title", ""), *(parent_meta.get("alt_titles") or [])]:
            pts = str(pt or "").strip()
            if len(pts) >= 2 and all(pts.lower() != x.lower() for x in [*queries, *parent_queries]):
                parent_queries.append(pts)

        if parent_queries:
            expanded_queries = [*queries, *parent_queries]
            for pq in parent_queries[:3]:
                for item in search_al(pq, per_page=6):
                    sc = score_media_candidate(expanded_queries, item, chapter_number=chapter_number)
                    all_candidates.append((sc, item))
                for md_item in search_mangadex_manga(pq, limit=5):
                    sc = score_media_candidate(expanded_queries, md_item, chapter_number=chapter_number)
                    all_candidates.append((sc, md_item))

            all_candidates.sort(key=lambda pair: pair[0], reverse=True)
            if all_candidates and all_candidates[0][0] >= 0.82:
                winner = all_candidates[0][1]
                if winner.get("source") != "anilist":
                    winner = _rebound_to_anilist(winner, expanded_queries, chapter_number, anilist_fn=search_al)
                return winner

    # ------------------------------------------------------------------
    # ÉTAPE 4 : Arbitrage IA (Groq / Ollama) vérifié par API
    # ------------------------------------------------------------------
    all_candidates.sort(key=lambda pair: pair[0], reverse=True)
    unique_cands: List[Dict[str, Any]] = []
    seen_titles = set()
    for _, cand in all_candidates:
        key = (cand.get("source"), (cand.get("title") or "").lower())
        if key not in seen_titles:
            seen_titles.add(key)
            unique_cands.append(cand)
        if len(unique_cands) >= 8:
            break

    sel_idx, llm_titles = _ask_llm_for_canonical_titles(queries[0], source_url, unique_cands)
    if sel_idx is not None and 0 <= sel_idx < len(unique_cands):
        chosen = unique_cands[sel_idx]
        return _rebound_to_anilist(chosen, [*queries, *llm_titles], chapter_number, anilist_fn=search_al) if chosen.get("source") != "anilist" else chosen

    for lt in llm_titles:
        probe_qs = [*queries, lt]
        for item in search_al(lt, per_page=5):
            if score_media_candidate([lt], item, chapter_number=chapter_number) >= 0.82:
                return item
        for mu_item in search_mangaupdates_manga(lt, limit=4):
            if score_media_candidate([lt], mu_item, chapter_number=chapter_number) >= 0.82:
                return _rebound_to_anilist(mu_item, probe_qs, chapter_number, anilist_fn=search_al)

    # Meilleur candidat algorithmique fiable (>= 0.80) si aucun autre niveau n'a tranché
    if all_candidates and all_candidates[0][0] >= 0.80:
        winner = all_candidates[0][1]
        if winner.get("source") != "anilist":
            winner = _rebound_to_anilist(winner, queries, chapter_number, anilist_fn=search_al)
        return winner

    # ------------------------------------------------------------------
    # ÉTAPE 5 : Ultime secours — Fiche série parente directe (webtoon sorti très récemment)
    # ------------------------------------------------------------------
    if parent_meta and (parent_meta.get("cover_url") or parent_meta.get("author") or parent_meta.get("synopsis")):
        return {
            "source": "source_site",
            "anilist_id": None,
            "title": (parent_meta.get("title") or queries[0])[:200],
            "alt_title": "",
            "all_titles": [parent_meta.get("title") or queries[0], *(parent_meta.get("alt_titles") or [])],
            "series_type": inferred_type,
            "author": (parent_meta.get("author") or "")[:200],
            "total_chapters": None,
            "cover_url": parent_meta.get("cover_url") or "",
            "banner_url": "",
            "synopsis": parent_meta.get("synopsis") or "",
            "genres": parent_meta.get("genres") or [],
            "status": "",
        }

    return None
