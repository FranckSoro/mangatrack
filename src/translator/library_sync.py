"""
Synchronisation automatique entre le Traducteur et la Bibliothèque MangaTrack.
- Extrait le titre propre de la série depuis le titre du chapitre, le fil d'Ariane ou son URL.
- Vérifie si l'œuvre existe déjà dans la bibliothèque de l'utilisateur (titre ou URL).
- Résout le vrai titre canonique et les métadonnées complètes via `tracker.catalog_resolver`
  (AniList `synonyms` -> MangaUpdates / MangaDex -> arbitrage IA -> fiche série parente).
- Répare automatiquement les fiches incomplètes existantes et fusionne les doublons sans perte.
"""
from __future__ import annotations

from decimal import Decimal
from difflib import SequenceMatcher
import logging
import re
import unicodedata
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from django.core.cache import cache
from django.db import transaction
from django.utils.text import slugify

from tracker.anilist import search_anilist_manga
from tracker.catalog_resolver import resolve_series_metadata, score_title_similarity
from tracker.models import Genre, ReadingEntry, Series, UserSeries
from .models import TranslatedChapter

logger = logging.getLogger(__name__)

_SITE_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—|•·:]\s*(?:"
    r"asura\s*scans?|asura\s*comic(?:s)?|flame\s*comics?|reaper\s*scans?|rimu\s*comics?|"
    r"mangadex|aniverse|webtoons?|toonily|manhuaus|manhuaplus|kunmanga|manganato|mangakakalot|"
    r"mangareader|comick|bato(?:\.to)?|read\s+online|read\s+free|english|français|vf|vo|raw|"
    r"scans?|comics?"
    r")\b.*)$",
    re.IGNORECASE,
)

_CHAPTER_SUFFIX_RE = re.compile(
    r"(?:\s*[-–—|•·:]?\s*(?:chapter|chapitre|chap\.?|ch\.?|episode|ep\.?|#)\s*\d+(?:[.,]\d+)?(?:\s*[-–—:|].*)?)$",
    re.IGNORECASE,
)

_GENERIC_TITLES = {
    "",
    "chapitre",
    "chapter",
    "chapitre sans titre",
    "sans titre",
    "planches importees",
    "planches importées",
    "untitled",
}

_MANHWA_HOSTS = (
    "asura",
    "flame",
    "reaper",
    "rimu",
    "webtoon",
    "toonily",
    "manhwa",
    "manhua",
    "aniverse",
)


def normalize_title(text: str) -> str:
    """Normalise un titre pour comparaison insensible à la casse, aux accents et à la ponctuation."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_only.lower()).strip()
    return cleaned


def extract_clean_series_title(chapter_title: str, source_url: str = "") -> str:
    """Extrait le nom propre de la série depuis le titre du chapitre ou le slug de l'URL."""
    title = (chapter_title or "").strip()
    title = re.sub(r"^(?:read|lire)\s+", "", title, flags=re.IGNORECASE).strip()

    for _ in range(4):
        prev = title
        title = _SITE_SUFFIX_RE.sub("", title).strip(" -–—|•·:")
        title = _CHAPTER_SUFFIX_RE.sub("", title).strip(" -–—|•·:")
        if title == prev:
            break

    if normalize_title(title) not in _GENERIC_TITLES and len(title) >= 2:
        return title[:200]

    if source_url:
        parsed = urlparse(source_url)
        segments = [seg for seg in parsed.path.split("/") if seg]
        candidates = []
        skip_words = {
            "series", "manga", "manhwa", "webtoon", "comic", "comics",
            "title", "read", "reader", "chapter", "chapitre", "chap", "ch", "episode", "ep",
        }
        for seg in segments:
            low = seg.lower()
            if low in skip_words:
                continue
            if re.fullmatch(r"\d+(?:[.-]\d+)?", low):
                continue
            if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}", low):
                continue
            seg_clean = re.sub(r"[-_](?:chapter|chapitre|chap|ch|ep)[-_]\d.*$", "", seg, flags=re.IGNORECASE)
            seg_clean = re.sub(r"-[0-9a-f]{6,10}$", "", seg_clean, flags=re.IGNORECASE)
            if len(seg_clean) >= 3:
                candidates.append(seg_clean)
        if candidates:
            best_slug = max(candidates, key=len)
            pretty = re.sub(r"[-_]+", " ", best_slug).strip().title()
            if len(pretty) >= 2:
                return pretty[:200]

    return (chapter_title or "Série traduite").strip()[:200]


def url_series_key(source_url: str) -> str:
    """Retourne une clé stable (domaine + préfixe série) pour reconnaître les chapitres d'une même série."""
    if not source_url:
        return ""
    parsed = urlparse(source_url)
    host = (parsed.netloc or "").lower().removeprefix("www.")
    path = (parsed.path or "").strip("/")
    if not host or not path:
        return ""
    prefix = re.sub(r"/(?:chapter|chapitre|chap|ch|episode|ep)(?:/.*|$)", "", path, flags=re.IGNORECASE)
    prefix = re.sub(r"[-_](?:chapter|chapitre|chap|ch|ep)[-_]\d.*$", "", prefix, flags=re.IGNORECASE)
    if not prefix or prefix.lower() in {"chapter", "read", "series", "manga", "comic", "comics"}:
        return ""
    return f"{host}/{prefix.lower()}"


def _titles_match_score(a: str, b: str) -> float:
    return max(
        score_title_similarity(a, b),
        SequenceMatcher(None, normalize_title(a), normalize_title(b)).ratio() if (normalize_title(a) and normalize_title(b)) else 0.0,
    )


def _infer_series_type(source_url: str, source_lang: str) -> str:
    low_url = (source_url or "").lower()
    if source_lang == "ko" or any(h in low_url for h in _MANHWA_HOSTS):
        return "manhwa"
    if source_lang == "zh-CN":
        return "manhua"
    if source_lang == "ja":
        return "manga"
    return "manhwa"


def is_series_incomplete(series: Series) -> bool:
    """Indique si une fiche `Series` manque encore de couverture ou d'auteur."""
    return not bool(series.cover_url) or not bool((series.author or "").strip())


def _apply_metadata_to_series(series: Series, meta: Dict[str, Any], *, update_title: bool = False) -> Series:
    """Complète les champs manquants d'une `Series` à partir d'une fiche résolue."""
    changed_fields: List[str] = []

    if update_title and meta.get("title"):
        new_title = str(meta["title"]).strip()[:200]
        if new_title and new_title != series.title:
            series.title = new_title
            changed_fields.append("title")

    aid = meta.get("anilist_id")
    if aid and not series.anilist_id:
        if not Series.objects.filter(anilist_id=aid).exclude(pk=series.pk).exists():
            series.anilist_id = int(aid)
            changed_fields.append("anilist_id")

    if not series.cover and not series.cover_external_url and meta.get("cover_url"):
        series.cover_external_url = str(meta["cover_url"])[:500]
        changed_fields.append("cover_external_url")

    if not series.banner_url and meta.get("banner_url"):
        series.banner_url = str(meta["banner_url"])[:500]
        changed_fields.append("banner_url")

    if not (series.author or "").strip() and meta.get("author"):
        series.author = str(meta["author"]).strip()[:200]
        changed_fields.append("author")

    if not (series.synopsis or "").strip() and meta.get("synopsis"):
        series.synopsis = str(meta["synopsis"]).strip()
        changed_fields.append("synopsis")

    if not series.total_chapters and meta.get("total_chapters"):
        series.total_chapters = int(meta["total_chapters"])
        changed_fields.append("total_chapters")

    if meta.get("series_type") in {"manga", "manhwa", "manhua", "novel"} and not series.anilist_id:
        if series.series_type != meta["series_type"]:
            series.series_type = meta["series_type"]
            changed_fields.append("series_type")

    if changed_fields:
        series.save(update_fields=changed_fields)

    for g_name in (meta.get("genres") or [])[:8]:
        g_clean = str(g_name).strip()[:50]
        if not g_clean:
            continue
        g_slug = slugify(g_clean) or g_clean.lower()
        genre_obj, _ = Genre.objects.get_or_create(slug=g_slug, defaults={"name": g_clean})
        series.genres.add(genre_obj)

    return series


def merge_duplicate_series(old_series: Series, target_series: Series) -> Series:
    """
    Fusionne proprement une coquille `old_series` vers la fiche canonique `target_series`
    sans perdre aucun chapitre lu (`ReadingEntry`), favori, modèle d'URL ou chapitre traduit (`TranslatedChapter`).
    """
    if old_series.pk == target_series.pk:
        return target_series

    with transaction.atomic():
        for old_us in UserSeries.objects.filter(series=old_series):
            target_us, created = UserSeries.objects.get_or_create(
                user=old_us.user,
                series=target_series,
                defaults={
                    "status": old_us.status,
                    "is_favorite": old_us.is_favorite,
                    "score": old_us.score,
                    "notes": old_us.notes,
                    "source_url_template": old_us.source_url_template,
                    "last_source_url": old_us.last_source_url,
                    "preferred_source_lang": old_us.preferred_source_lang,
                    "preferred_target_lang": old_us.preferred_target_lang,
                },
            )
            if not created:
                us_updates: List[str] = []
                if old_us.is_favorite and not target_us.is_favorite:
                    target_us.is_favorite = True
                    us_updates.append("is_favorite")
                if old_us.score and not target_us.score:
                    target_us.score = old_us.score
                    us_updates.append("score")
                if old_us.source_url_template and not target_us.source_url_template:
                    target_us.source_url_template = old_us.source_url_template
                    us_updates.append("source_url_template")
                if old_us.last_source_url and not target_us.last_source_url:
                    target_us.last_source_url = old_us.last_source_url
                    us_updates.append("last_source_url")
                if us_updates:
                    target_us.save(update_fields=us_updates)

            existing_chapters = set(
                ReadingEntry.objects.filter(user_series=target_us).values_list("chapter_number", flat=True)
            )
            for entry in ReadingEntry.objects.filter(user_series=old_us):
                if entry.chapter_number in existing_chapters:
                    entry.delete()
                else:
                    entry.user_series = target_us
                    entry.save(update_fields=["user_series"])
                    existing_chapters.add(entry.chapter_number)

            old_us.delete()

        TranslatedChapter.objects.filter(series=old_series).update(series=target_series)
        old_series.delete()

    return target_series


def repair_incomplete_series(
    series: Series,
    *,
    source_url: str = "",
    series_title_hint: str = "",
    series_page_url: str = "",
    chapter_number: Optional[Decimal] = None,
    force: bool = False,
) -> Tuple[Series, bool]:
    """
    Répare une fiche `Series` incomplète via le résolveur canonique multi-sources.
    Retourne `(canonical_series, was_repaired)`.
    """
    if not force and not is_series_incomplete(series):
        return series, False

    cooldown_key = f"series_repair_cooldown:{series.id}"
    if not force and cache.get(cooldown_key):
        return series, False

    if not source_url or chapter_number is None:
        sample_tc = (
            TranslatedChapter.objects.filter(series=series, source_mode="url")
            .exclude(source_url="")
            .order_by("-chapter_number", "-last_opened_at")
            .first()
        )
        if sample_tc:
            source_url = source_url or sample_tc.source_url
            if chapter_number is None:
                chapter_number = sample_tc.chapter_number

    if not source_url:
        sample_us = UserSeries.objects.filter(series=series).exclude(last_source_url="").first()
        if sample_us:
            source_url = sample_us.last_source_url

    had_no_cover_and_no_anilist = (not series.cover_url) and (series.anilist_id is None)
    meta = resolve_series_metadata(
        series.title,
        source_url=source_url,
        series_title_hint=series_title_hint,
        series_page_url=series_page_url,
        chapter_number=chapter_number,
        inferred_type=series.series_type or "manhwa",
        anilist_search_fn=search_anilist_manga,
    )
    if not meta:
        cache.set(cooldown_key, True, timeout=6 * 3600)
        return series, False

    aid = meta.get("anilist_id")
    if aid:
        existing_target = Series.objects.filter(anilist_id=aid).exclude(pk=series.pk).first()
        if existing_target:
            _apply_metadata_to_series(existing_target, meta, update_title=False)
            merged = merge_duplicate_series(series, existing_target)
            return merged, True

    # Mettre à jour vers le vrai titre officiel si la fiche était une coquille auto-créée ou mal orthographiée
    should_replace_title = had_no_cover_and_no_anilist or (series.title == series.title.lower())
    _apply_metadata_to_series(series, meta, update_title=should_replace_title)
    cache.delete(cooldown_key)
    return series, True


def _get_or_create_series_from_meta(user, clean_title: str, meta: Optional[Dict[str, Any]], inferred_type: str) -> Series:
    if meta:
        aid = meta.get("anilist_id")
        if aid:
            existing = Series.objects.filter(anilist_id=aid).first()
            if existing:
                return _apply_metadata_to_series(existing, meta, update_title=False)

        canonical_title = (meta.get("title") or clean_title)[:200]
        existing_by_title = Series.objects.filter(title__iexact=canonical_title).first()
        if existing_by_title:
            return _apply_metadata_to_series(existing_by_title, meta, update_title=False)

        series = Series.objects.create(
            anilist_id=int(aid) if aid else None,
            title=canonical_title,
            author=(meta.get("author") or "")[:200],
            series_type=meta.get("series_type") or inferred_type,
            total_chapters=meta.get("total_chapters"),
            cover_external_url=(meta.get("cover_url") or "")[:500],
            banner_url=(meta.get("banner_url") or "")[:500],
            synopsis=meta.get("synopsis") or "",
            created_by=user,
        )
        for g_name in (meta.get("genres") or [])[:8]:
            g_clean = str(g_name).strip()[:50]
            if not g_clean:
                continue
            g_slug = slugify(g_clean) or g_clean.lower()
            genre_obj, _ = Genre.objects.get_or_create(slug=g_slug, defaults={"name": g_clean})
            series.genres.add(genre_obj)
        return series

    return Series.objects.create(
        title=clean_title[:200],
        author="",
        series_type=inferred_type,
        created_by=user,
    )


def resolve_or_create_user_series(
    user,
    chapter_title: str,
    source_url: str = "",
    source_lang: str = "auto",
    target_lang: str = "fr",
    explicit_series_id=None,
    series_title_hint: str = "",
    series_page_url: str = "",
    chapter_number: Optional[Decimal] = None,
) -> Tuple[Optional[UserSeries], bool]:
    """
    Vérifie si l'œuvre traduite existe déjà dans la bibliothèque de l'utilisateur.
    Sinon, résout son vrai titre canonique (AniList synonyms / MangaUpdates / MangaDex / IA / fiche parente),
    ou répare à la volée une fiche existante incomplète, puis l'ajoute automatiquement.
    """
    # 1. Série explicitement choisie par l'utilisateur
    if explicit_series_id:
        us = (
            UserSeries.objects.filter(user=user, series_id=explicit_series_id)
            .select_related("series")
            .first()
        )
        if us:
            return us, False

    clean_title = extract_clean_series_title(series_title_hint or chapter_title, source_url)
    target_key = url_series_key(source_url)

    # 2. Recherche dans la bibliothèque existante de l'utilisateur (URL série ou titre proche)
    user_library = list(UserSeries.objects.filter(user=user).select_related("series"))
    matched_us: Optional[UserSeries] = None
    if target_key:
        for us in user_library:
            if (
                url_series_key(us.source_url_template) == target_key
                or url_series_key(us.last_source_url) == target_key
            ):
                matched_us = us
                break

    if matched_us is None:
        best_us = None
        best_us_score = 0.0
        for us in user_library:
            score = _titles_match_score(clean_title, us.series.title)
            if score > best_us_score:
                best_us_score = score
                best_us = us
        if best_us and best_us_score >= 0.84:
            matched_us = best_us

    if matched_us is not None:
        if is_series_incomplete(matched_us.series):
            repaired_series, was_repaired = repair_incomplete_series(
                matched_us.series,
                source_url=source_url,
                series_title_hint=series_title_hint,
                series_page_url=series_page_url,
                chapter_number=chapter_number,
            )
            if was_repaired:
                matched_us = (
                    UserSeries.objects.filter(user=user, series=repaired_series)
                    .select_related("series")
                    .first()
                    or matched_us
                )
        return matched_us, False

    if normalize_title(clean_title) in _GENERIC_TITLES:
        return None, False

    # 3. Recherche dans le catalogue local MangaTrack (uniquement les fiches déjà complètes, ou réparation)
    best_local = None
    best_local_score = 0.0
    tokens = [w for w in normalize_title(clean_title).split() if len(w) >= 3]
    local_qs = Series.objects.filter(title__icontains=tokens[0])[:40] if tokens else Series.objects.all()[:60]
    for s in local_qs:
        score = _titles_match_score(clean_title, s.title)
        if score > best_local_score:
            best_local_score = score
            best_local = s

    if best_local and best_local_score >= 0.86:
        if is_series_incomplete(best_local):
            best_local, _ = repair_incomplete_series(
                best_local,
                source_url=source_url,
                series_title_hint=series_title_hint,
                series_page_url=series_page_url,
                chapter_number=chapter_number,
            )
        us, created = UserSeries.objects.get_or_create(
            user=user,
            series=best_local,
            defaults={
                "status": "en_cours",
                "preferred_source_lang": (source_lang or "auto")[:10],
                "preferred_target_lang": (target_lang or "fr")[:10],
            },
        )
        return us, created

    # 4. Résolution canonique multi-sources (AniList synonyms -> MangaUpdates/MangaDex -> IA -> fiche parente)
    inferred_type = _infer_series_type(source_url, source_lang)
    meta = None
    try:
        meta = resolve_series_metadata(
            clean_title,
            source_url=source_url,
            series_title_hint=series_title_hint,
            series_page_url=series_page_url,
            chapter_number=chapter_number,
            inferred_type=inferred_type,
            anilist_search_fn=search_anilist_manga,
        )
    except Exception as exc:
        logger.warning("Résolution multi-catalogues ignorée (%s)", exc)

    series = _get_or_create_series_from_meta(user, clean_title, meta, inferred_type)
    us, created = UserSeries.objects.get_or_create(
        user=user,
        series=series,
        defaults={
            "status": "en_cours",
            "preferred_source_lang": (source_lang or "auto")[:10],
            "preferred_target_lang": (target_lang or "fr")[:10],
        },
    )
    return us, created


def record_chapter_progress(user_series: UserSeries, chapter_number: Optional[Decimal]) -> bool:
    """
    Enregistre automatiquement le chapitre traduit dans la progression de la bibliothèque
    (sans créer de doublon si déjà enregistré pour ce chapitre).
    """
    if user_series is None or chapter_number is None or chapter_number <= 0:
        return False

    already_logged = ReadingEntry.objects.filter(
        user_series=user_series,
        chapter_number=chapter_number,
    ).exists()

    updated_fields = []
    if user_series.status == "a_lire":
        user_series.status = "en_cours"
        updated_fields.append("status")

    if user_series.series.total_chapters and chapter_number >= Decimal(user_series.series.total_chapters):
        if user_series.status != "termine":
            user_series.status = "termine"
            if "status" not in updated_fields:
                updated_fields.append("status")

    if updated_fields:
        user_series.save(update_fields=updated_fields)

    if already_logged:
        return False

    ReadingEntry.objects.create(user_series=user_series, chapter_number=chapter_number)
    return True
