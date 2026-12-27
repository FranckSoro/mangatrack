"""
Synchronisation automatique entre le Traducteur et la Bibliothèque MangaTrack.
- Extrait le titre propre de la série depuis le titre du chapitre ou son URL.
- Vérifie si l'œuvre existe déjà dans la bibliothèque de l'utilisateur (titre ou URL).
- Sinon l'enrichit automatiquement via AniList GraphQL (couverture, bannière, synopsis, genres, auteur)
  ou crée une fiche propre, puis l'ajoute à la bibliothèque.
- Enregistre automatiquement l'avancement du chapitre lu (sans doublon) et le modèle d'URL.
"""
from __future__ import annotations

from decimal import Decimal
from difflib import SequenceMatcher
import logging
import re
import unicodedata
from typing import Optional, Tuple
from urllib.parse import urlparse

from django.utils.text import slugify

from tracker.anilist import search_anilist_manga
from tracker.models import Genre, ReadingEntry, Series, UserSeries, format_chapter_value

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

    # Nettoyer les préfixes génériques ("Read ...", "Lire ...")
    title = re.sub(r"^(?:read|lire)\s+", "", title, flags=re.IGNORECASE).strip()

    # Retirer les suffixes de nom de site et de chapitre (plusieurs passes au cas où ils s'enchaînent)
    for _ in range(3):
        prev = title
        title = _SITE_SUFFIX_RE.sub("", title).strip(" -–—|•·:")
        title = _CHAPTER_SUFFIX_RE.sub("", title).strip(" -–—|•·:")
        if title == prev:
            break

    if normalize_title(title) not in _GENERIC_TITLES and len(title) >= 2:
        return title[:200]

    # Repli sur le slug de l'URL (ex: /series/my-slain-dragon-bride-3f2a9c/chapter/25)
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
            # Retirer un éventuel suffixe "-chapter-25" collé au slug
            seg_clean = re.sub(r"[-_](?:chapter|chapitre|chap|ch|ep)[-_]\d.*$", "", seg, flags=re.IGNORECASE)
            # Retirer un éventuel hash aléatoire court en fin de slug (ex. AsuraScans "-2a8bc1f0")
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
    # Supprimer la partie /chapter/XX ou -chapter-XX
    prefix = re.sub(r"/(?:chapter|chapitre|chap|ch|episode|ep)(?:/.*|$)", "", path, flags=re.IGNORECASE)
    prefix = re.sub(r"[-_](?:chapter|chapitre|chap|ch|ep)[-_]\d.*$", "", prefix, flags=re.IGNORECASE)
    # Ne pas retourner un préfixe trop générique (ex: /chapter/uuid sur MangaDex)
    if not prefix or prefix.lower() in {"chapter", "read", "series", "manga", "comic", "comics"}:
        return ""
    return f"{host}/{prefix.lower()}"


def _titles_match_score(a: str, b: str) -> float:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= 5 and len(nb) >= 5 and (na in nb or nb in na):
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        return max(0.82, len(shorter) / len(longer))
    return SequenceMatcher(None, na, nb).ratio()


def _infer_series_type(source_url: str, source_lang: str) -> str:
    low_url = (source_url or "").lower()
    if source_lang == "ko" or any(h in low_url for h in _MANHWA_HOSTS):
        return "manhwa"
    if source_lang == "zh-CN":
        return "manhua"
    if source_lang == "ja":
        return "manga"
    return "manhwa"


def resolve_or_create_user_series(
    user,
    chapter_title: str,
    source_url: str = "",
    source_lang: str = "auto",
    target_lang: str = "fr",
    explicit_series_id=None,
) -> Tuple[Optional[UserSeries], bool]:
    """
    Vérifie si l'œuvre traduite existe déjà dans la bibliothèque de l'utilisateur.
    Sinon, la retrouve (catalogue local ou AniList GraphQL) ou la crée, puis l'ajoute automatiquement.
    Retourne (user_series, auto_added_to_library).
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

    clean_title = extract_clean_series_title(chapter_title, source_url)
    target_key = url_series_key(source_url)

    # 2. Recherche dans la bibliothèque existante de l'utilisateur (URL série ou titre proche)
    user_library = list(UserSeries.objects.filter(user=user).select_related("series"))
    if target_key:
        for us in user_library:
            if (
                url_series_key(us.source_url_template) == target_key
                or url_series_key(us.last_source_url) == target_key
            ):
                return us, False

    best_us = None
    best_us_score = 0.0
    for us in user_library:
        score = _titles_match_score(clean_title, us.series.title)
        if score > best_us_score:
            best_us_score = score
            best_us = us
    if best_us and best_us_score >= 0.82:
        return best_us, False

    if normalize_title(clean_title) in _GENERIC_TITLES:
        return None, False

    # 3. Recherche dans le catalogue local MangaTrack (partagé entre utilisateurs)
    best_local = None
    best_local_score = 0.0
    first_word = (normalize_title(clean_title).split() or [""])[0]
    local_qs = Series.objects.filter(title__icontains=first_word)[:40] if len(first_word) >= 3 else Series.objects.all()[:60]
    for s in local_qs:
        score = _titles_match_score(clean_title, s.title)
        if score > best_local_score:
            best_local_score = score
            best_local = s
    if best_local and best_local_score >= 0.85:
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

    # 4. Enrichissement automatique gratuit via AniList GraphQL (couverture, bannière, synopsis, genres)
    series = None
    try:
        candidates = search_anilist_manga(clean_title, per_page=5)
        best_al = None
        best_al_score = 0.0
        for item in candidates:
            s1 = _titles_match_score(clean_title, item.get("title", ""))
            s2 = _titles_match_score(clean_title, item.get("alt_title", ""))
            score = max(s1, s2)
            if score > best_al_score:
                best_al_score = score
                best_al = item

        if best_al and best_al_score >= 0.72:
            aid = best_al["anilist_id"]
            series = Series.objects.filter(anilist_id=aid).first()
            if series is None:
                series = Series.objects.create(
                    anilist_id=aid,
                    title=best_al["title"][:200],
                    author=best_al.get("author", "Auteur inconnu")[:200],
                    series_type=best_al.get("series_type", "manga"),
                    total_chapters=best_al.get("total_chapters"),
                    cover_external_url=best_al.get("cover_url", "")[:1000],
                    banner_url=best_al.get("banner_url", "")[:1000],
                    synopsis=best_al.get("synopsis", ""),
                    created_by=user,
                )
                for g_name in best_al.get("genres", [])[:8]:
                    g_clean = g_name[:50]
                    g_slug = slugify(g_clean) or g_clean.lower()
                    genre_obj, _ = Genre.objects.get_or_create(
                        slug=g_slug,
                        defaults={"name": g_clean},
                    )
                    series.genres.add(genre_obj)
    except Exception as exc:
        logger.warning("Auto-enrichissement AniList ignoré (%s)", exc)

    # 5. Repli : créer une fiche propre dans le catalogue si AniList n'a pas de correspondance exacte
    if series is None:
        series = Series.objects.create(
            title=clean_title[:200],
            author="",
            series_type=_infer_series_type(source_url, source_lang),
            created_by=user,
        )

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
