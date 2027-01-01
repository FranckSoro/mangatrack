"""
Service métier de liaison et de synchronisation multi-sources (AniVerse FR & Asura Scans EN).

Fonctionnalités :
- Auto-liaison exacte AniVerse via `anilist_id` (`/api/manga/known?alIds=...`).
- Auto-liaison Asura Scans via recherche + `score_title_similarity` (>= 0.85).
- Résolution/création canonique d'une `Series` depuis un résultat de source (Explorer -> + Suivre).
- Synchronisation incrémentale des `ChapterRelease` avec notifications différenciées FR vs En avance
  et déduplication stricte sur la progression réelle (`last_chapter_read`).
- Synchronisation passive ultra-légère via le flux des dernières sorties (`sync_from_latest_feed`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone

from .anilist import fetch_anilist_media
from .catalog_resolver import resolve_series_metadata, score_title_similarity
from .models import (
    ChapterRelease,
    Genre,
    Notification,
    NotificationPreference,
    ScanSource,
    Series,
    SeriesSourceLink,
    UserSeries,
    format_chapter_value,
)
from .sources_client import (
    SourceWorkerError,
    fetch_source_chapters,
    fetch_source_latest,
    resolve_known_anilist,
    search_source,
)

logger = logging.getLogger(__name__)

DEFAULT_SCAN_SOURCES = (
    {
        'key': 'aniverse',
        'name': 'AniVerse',
        'language': 'fr',
        'base_url': 'https://aniverse.fr',
        'priority': 10,
    },
    {
        'key': 'asurascans',
        'name': 'Asura Scans',
        'language': 'en',
        'base_url': 'https://asurascans.com',
        'priority': 20,
    },
)


@dataclass
class SyncReport:
    links_checked: int = 0
    chapters_added: int = 0
    chapters_updated: int = 0
    notifications_sent: int = 0
    errors: List[str] = field(default_factory=list)


def ensure_default_sources() -> Dict[str, ScanSource]:
    out: Dict[str, ScanSource] = {}
    for cfg in DEFAULT_SCAN_SOURCES:
        src, _ = ScanSource.objects.get_or_create(
            key=cfg['key'],
            defaults={k: v for k, v in cfg.items() if k != 'key'},
        )
        out[src.key] = src
    return out


def _parse_decimal(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = Decimal(str(raw).strip())
        if dec < 0 or dec >= Decimal('100000'):
            return None
        return dec.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or val.startswith('0001-01-01'):
        return None
    try:
        dt = datetime.fromisoformat(val.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=dt_timezone.utc)
        return dt
    except ValueError:
        return None


def link_series_to_source(
    series: Series,
    source: ScanSource,
    *,
    source_series_id: str,
    source_url: str,
    source_base_slug: str = '',
) -> SeriesSourceLink:
    """Create or update the canonical link between a `Series` and a `ScanSource`."""
    clean_id = (source_series_id or '').strip()[:255]
    clean_slug = (source_base_slug or clean_id).strip()[:255]
    clean_url = (source_url or '').strip()[:1000]

    existing = SeriesSourceLink.objects.filter(source=source, source_series_id=clean_id).first()
    if existing and existing.series_id != series.id:
        # Preserve unique constraint (source, source_series_id)
        return existing

    link, _ = SeriesSourceLink.objects.update_or_create(
        series=series,
        source=source,
        defaults={
            'source_series_id': clean_id,
            'source_base_slug': clean_slug,
            'source_url': clean_url,
        },
    )
    return link


def _create_series_from_catalog_dict(
    media: Dict[str, Any],
    source_item: Dict[str, Any],
    created_by: User,
) -> Series:
    fallback_title = str(source_item.get('title') or source_item.get('slug') or 'Série').strip()[:200]
    series_type = str(media.get('series_type') or source_item.get('series_type') or 'manhwa').lower()
    if series_type not in {'manga', 'manhwa', 'manhua', 'novel'}:
        series_type = 'manhwa'
    series = Series.objects.create(
        title=str(media.get('title') or fallback_title)[:200],
        series_type=series_type,
        author=str(media.get('author') or source_item.get('author') or '')[:200],
        cover_external_url=str(media.get('cover_url') or source_item.get('cover_url') or '')[:500],
        banner_url=str(media.get('banner_url') or '')[:500],
        synopsis=str(media.get('synopsis') or source_item.get('description') or ''),
        anilist_id=media.get('anilist_id'),
        total_chapters=media.get('total_chapters'),
        created_by=created_by,
    )
    for g_name in (media.get('genres') or [])[:10]:
        g_clean = str(g_name).strip()[:100]
        if g_clean:
            genre_obj, _ = Genre.objects.get_or_create(
                name=g_clean,
                defaults={'slug': g_clean.lower().replace(' ', '-')[:50]},
            )
            series.genres.add(genre_obj)
    return series


def resolve_or_create_series_from_source_item(
    source_item: Dict[str, Any],
    *,
    source: ScanSource,
    created_by: User,
) -> Tuple[Series, SeriesSourceLink]:
    """
    Resolve a source catalog item (from AniVerse or Asura Scans) into a canonical `Series`
    and ensure its `SeriesSourceLink` is attached.
    """
    source_series_id = str(source_item.get('source_series_id') or source_item.get('base_slug') or source_item.get('slug') or '').strip()
    source_base_slug = str(source_item.get('base_slug') or source_series_id).strip()
    source_url = str(source_item.get('series_url') or '').strip()
    title = str(source_item.get('title') or source_series_id).strip()[:200]
    anilist_id = source_item.get('anilist_id')

    # 1. Existing link by (source, source_series_id)
    existing_link = (
        SeriesSourceLink.objects.filter(source=source, source_series_id=source_series_id)
        .select_related('series')
        .first()
    )
    if existing_link:
        if source_url and existing_link.source_url != source_url:
            existing_link.source_url = source_url[:1000]
            existing_link.save(update_fields=['source_url'])
        return existing_link.series, existing_link

    series: Optional[Series] = None

    # 2. Exact match by AniList ID (native on AniVerse!)
    if anilist_id:
        try:
            al_int = int(anilist_id)
            series = Series.objects.filter(anilist_id=al_int).first()
            if series is None:
                media = fetch_anilist_media(al_int)
                if media:
                    series = _create_series_from_catalog_dict(media, source_item, created_by)
        except Exception as exc:
            logger.warning('AniList lookup failed for alId=%s: %s', anilist_id, exc)

    # 3. Match existing local Series by title / alt_titles similarity
    if series is None:
        queries = [title, *(source_item.get('alt_titles') or [])]
        best_series = None
        best_score = 0.0
        for candidate in Series.objects.only('id', 'title').iterator():
            for q in queries[:5]:
                sc = score_title_similarity(q, candidate.title)
                if sc > best_score:
                    best_score = sc
                    best_series = candidate
        if best_series is not None and best_score >= 0.88:
            series = best_series

    # 4. Canonical multi-catalog resolution (AniList / MangaUpdates / MangaDex)
    if series is None:
        try:
            resolved = resolve_series_metadata(
                title,
                series_title_hint=title,
                series_page_url=source_url,
                inferred_type=str(source_item.get('series_type') or 'manhwa'),
            )
            if resolved:
                if resolved.get('anilist_id'):
                    series = Series.objects.filter(anilist_id=resolved['anilist_id']).first()
                if series is None:
                    series = _create_series_from_catalog_dict(resolved, source_item, created_by)
        except Exception as exc:
            logger.warning('Canonical series resolution failed for %s: %s', title, exc)

    # 5. Direct creation from source metadata if still unresolved
    if series is None:
        raw_type = str(source_item.get('series_type') or 'manhwa').lower()
        if raw_type not in {'manga', 'manhwa', 'manhua', 'novel'}:
            raw_type = 'manhwa'
        series = Series.objects.create(
            title=title,
            series_type=raw_type,
            author=str(source_item.get('author') or '')[:200],
            cover_external_url=str(source_item.get('cover_url') or '')[:500],
            synopsis=str(source_item.get('description') or ''),
            created_by=created_by,
        )

    link = link_series_to_source(
        series,
        source,
        source_series_id=source_series_id,
        source_url=source_url,
        source_base_slug=source_base_slug,
    )
    return series, link


def auto_match_aniverse_for_series(series_qs: Iterable[Series]) -> int:
    """
    Batch-link MangaTrack `Series` that have an `anilist_id` against AniVerse's `/api/manga/known`
    endpoint in a single fast JSON request (100% exact matching, zero homonym mistakes).
    """
    sources = ensure_default_sources()
    aniverse = sources.get('aniverse')
    if not aniverse or not aniverse.is_enabled:
        return 0

    candidates = [s for s in series_qs if s.anilist_id]
    if not candidates:
        return 0

    already_linked_ids = set(
        SeriesSourceLink.objects.filter(source=aniverse, series_id__in=[s.id for s in candidates]).values_list(
            'series_id', flat=True
        )
    )
    to_check = [s for s in candidates if s.id not in already_linked_ids]
    if not to_check:
        return 0

    al_to_series = {int(s.anilist_id): s for s in to_check if s.anilist_id}
    mapping = resolve_known_anilist('aniverse', list(al_to_series.keys()))

    linked_count = 0
    for al_id, info in mapping.items():
        series = al_to_series.get(al_id)
        slug = str(info.get('slug') or '').strip()
        series_url = str(info.get('series_url') or '').strip()
        if series and slug and series_url:
            link_series_to_source(
                series,
                aniverse,
                source_series_id=slug,
                source_url=series_url,
                source_base_slug=slug,
            )
            linked_count += 1
    aniverse.mark_healthy()
    return linked_count


def auto_match_aniverse_by_title(series: Series, *, min_similarity: float = 0.85) -> Optional[SeriesSourceLink]:
    """Fallback title search on AniVerse FR when a series has no `anilist_id` or wasn't matched by `alId`."""
    sources = ensure_default_sources()
    aniverse = sources.get('aniverse')
    if not aniverse or not aniverse.is_enabled:
        return None

    existing = SeriesSourceLink.objects.filter(series=series, source=aniverse).first()
    if existing:
        return existing

    results = search_source('aniverse', series.title, page=1, page_size=8)
    best_item = None
    best_score = 0.0
    for item in results:
        titles_to_compare = [item.get('title', ''), *(item.get('alt_titles') or [])]
        for candidate_title in titles_to_compare:
            sc = score_title_similarity(series.title, str(candidate_title))
            if sc > best_score:
                best_score = sc
                best_item = item

    if best_item and best_score >= min_similarity:
        aniverse.mark_healthy()
        slug = str(best_item.get('source_series_id') or best_item.get('slug') or '').strip()
        return link_series_to_source(
            series,
            aniverse,
            source_series_id=slug,
            source_url=str(best_item.get('series_url') or ''),
            source_base_slug=slug,
        )
    return None


def auto_match_asurascans_for_series(series: Series, *, min_similarity: float = 0.85) -> Optional[SeriesSourceLink]:
    """Search Asura Scans for `series.title` and link if a high-confidence match is found."""
    sources = ensure_default_sources()
    asura = sources.get('asurascans')
    if not asura or not asura.is_enabled:
        return None

    existing = SeriesSourceLink.objects.filter(series=series, source=asura).first()
    if existing:
        return existing

    results = search_source('asurascans', series.title, page=1, page_size=8)
    best_item = None
    best_score = 0.0
    for item in results:
        titles_to_compare = [item.get('title', ''), *(item.get('alt_titles') or [])]
        for candidate_title in titles_to_compare:
            sc = score_title_similarity(series.title, str(candidate_title))
            if sc > best_score:
                best_score = sc
                best_item = item

    if best_item and best_score >= min_similarity:
        asura.mark_healthy()
        return link_series_to_source(
            series,
            asura,
            source_series_id=str(best_item.get('base_slug') or best_item.get('source_series_id') or ''),
            source_url=str(best_item.get('series_url') or ''),
            source_base_slug=str(best_item.get('base_slug') or ''),
        )
    return None


def _emit_notifications_for_new_releases(
    source_link: SeriesSourceLink,
    new_releases: List[ChapterRelease],
) -> int:
    """
    Create targeted, deduplicated in-app notifications for users actively following the series (`en_cours`).
    - FR releases -> category `CHAPTER_UPDATE`, gated by `notify_fr_releases`.
    - Non-FR releases -> category `CHAPTER_EARLY_ACCESS`, gated by `notify_early_access_releases`,
      skipped if the chapter is locked or already available in FR on the same series.
    - Deduplication: never notifies a user whose `last_chapter_read >= chapter_number`.
    """
    unlocked = [r for r in new_releases if not r.is_effectively_locked]
    if not unlocked:
        return 0

    is_fr = source_link.source.is_french
    series = source_link.series

    if not is_fr:
        fr_numbers = set(
            ChapterRelease.objects.filter(
                source_link__series=series,
                source_link__source__language__istartswith='fr',
            )
            .filter(Q(is_locked=False) | Q(unlock_at__lte=timezone.now()))
            .values_list('chapter_number', flat=True)
        )
        unlocked = [r for r in unlocked if r.chapter_number not in fr_numbers]
        if not unlocked:
            return 0

    # Notify on the highest newly detected chapter per sync batch so users don't get spammed with 10 alerts at once
    unlocked.sort(key=lambda r: r.chapter_number, reverse=True)
    top_release = unlocked[0]
    extra_count = len(unlocked) - 1

    followers = (
        UserSeries.objects.filter(series=series, status='en_cours')
        .select_related('user')
        .annotate(last_chapter=Max('reading_entries__chapter_number'))
    )
    if not followers:
        return 0

    user_ids = [us.user_id for us in followers]
    prefs_by_user = {
        p.user_id: p
        for p in NotificationPreference.objects.filter(user_id__in=user_ids)
    }

    try:
        target_url = reverse('tracker:series_detail', kwargs={'slug': series.slug})
    except Exception:
        target_url = f'/library/{series.slug}/'

    category = 'CHAPTER_UPDATE' if is_fr else 'CHAPTER_EARLY_ACCESS'
    ch_label = format_chapter_value(top_release.chapter_number)
    suffix = f' (+{extra_count} autres)' if extra_count > 0 else ''
    if is_fr:
        message = f"Nouveau chapitre VF : {series.title} — Ch. {ch_label}{suffix}"
    else:
        message = f"Traduit en avance : {series.title} — Ch. {ch_label}{suffix}"

    to_create: List[Notification] = []
    for us in followers:
        last_read = us.last_chapter if us.last_chapter is not None else Decimal('0')
        if last_read >= top_release.chapter_number:
            continue  # Already read (e.g. read in advance on Asura before AniVerse FR caught up!)

        pref = prefs_by_user.get(us.user_id)
        if pref is not None:
            if not pref.in_app_enabled:
                continue
            if is_fr and not pref.notify_fr_releases:
                continue
            if not is_fr and not pref.notify_early_access_releases:
                continue

        to_create.append(
            Notification(
                user=us.user,
                message=message,
                category=category,
                target_url=target_url,
            )
        )

    if to_create:
        Notification.objects.bulk_create(to_create)
    return len(to_create)


def upsert_chapters_for_link(
    source_link: SeriesSourceLink,
    raw_chapters: List[Dict[str, Any]],
    *,
    emit_notifications: bool = True,
    updated_series_url: str = '',
) -> Tuple[int, int, int]:
    """
    Idempotently upsert `ChapterRelease` entries for a `SeriesSourceLink`.
    Returns `(added_count, updated_count, notifications_sent)`.
    """
    existing_map = {
        c.chapter_number: c
        for c in ChapterRelease.objects.filter(source_link=source_link)
    }
    had_chapters_before = len(existing_map) > 0

    added_releases: List[ChapterRelease] = []
    updated_count = 0

    with transaction.atomic():
        for raw in raw_chapters:
            ch_num = _parse_decimal(raw.get('chapter_number'))
            ch_url = str(raw.get('chapter_url') or '').strip()[:1000]
            if ch_num is None or not ch_url:
                continue

            pub_at = _parse_iso_dt(raw.get('published_at'))
            unlock_at = _parse_iso_dt(raw.get('unlock_at'))
            is_locked = bool(raw.get('is_locked', False))
            title = str(raw.get('title') or '').strip()[:255]
            source_ch_id = str(raw.get('source_chapter_id') or '').strip()[:255]
            preview_url = str(raw.get('preview_image_url') or '').strip()[:1000]

            existing = existing_map.get(ch_num)
            if existing is None:
                rel = ChapterRelease.objects.create(
                    source_link=source_link,
                    chapter_number=ch_num,
                    source_chapter_id=source_ch_id,
                    title=title,
                    chapter_url=ch_url,
                    preview_image_url=preview_url,
                    published_at=pub_at,
                    is_locked=is_locked,
                    unlock_at=unlock_at,
                )
                existing_map[ch_num] = rel
                added_releases.append(rel)
            else:
                changed_fields: List[str] = []
                if existing.chapter_url != ch_url:
                    existing.chapter_url = ch_url
                    changed_fields.append('chapter_url')
                if preview_url and existing.preview_image_url != preview_url:
                    existing.preview_image_url = preview_url
                    changed_fields.append('preview_image_url')
                if title and existing.title != title:
                    existing.title = title
                    changed_fields.append('title')
                if pub_at and existing.published_at != pub_at:
                    existing.published_at = pub_at
                    changed_fields.append('published_at')
                if existing.is_locked != is_locked:
                    existing.is_locked = is_locked
                    changed_fields.append('is_locked')
                if existing.unlock_at != unlock_at:
                    existing.unlock_at = unlock_at
                    changed_fields.append('unlock_at')
                if changed_fields:
                    existing.save(update_fields=changed_fields)
                    updated_count += 1

        # Refresh denormalized latest metadata on SeriesSourceLink
        all_unlocked = [c for c in existing_map.values() if not c.is_effectively_locked]
        pool = all_unlocked or list(existing_map.values())
        if pool:
            latest = max(pool, key=lambda c: c.chapter_number)
            source_link.latest_chapter_number = latest.chapter_number
            source_link.latest_chapter_at = latest.effective_date
        if updated_series_url and updated_series_url != source_link.source_url:
            source_link.source_url = updated_series_url[:1000]
        source_link.last_synced_at = timezone.now()
        source_link.sync_error_count = 0
        source_link.last_sync_error = ''
        source_link.save(
            update_fields=[
                'source_url',
                'latest_chapter_number',
                'latest_chapter_at',
                'last_synced_at',
                'sync_error_count',
                'last_sync_error',
            ]
        )

    notifications_sent = 0
    if emit_notifications and had_chapters_before and added_releases:
        notifications_sent = _emit_notifications_for_new_releases(source_link, added_releases)

    return len(added_releases), updated_count, notifications_sent


def sync_series_link(
    source_link: SeriesSourceLink,
    *,
    emit_notifications: bool = True,
) -> Tuple[int, int, int]:
    """Fetch complete chapter list from the worker and sync a single `SeriesSourceLink`."""
    source = source_link.source
    try:
        detail = fetch_source_chapters(
            source.key,
            series_url=source_link.source_url,
            source_series_id=source_link.source_base_slug or source_link.source_series_id,
        )
    except SourceWorkerError as exc:
        source_link.sync_error_count = min(source_link.sync_error_count + 1, 99)
        source_link.last_sync_error = str(exc)[:500]
        source_link.save(update_fields=['sync_error_count', 'last_sync_error'])
        source.mark_error(str(exc))
        raise

    source.mark_healthy()
    chapters = detail.get('chapters') or []
    healed_url = str(detail.get('series_url') or '').strip()
    return upsert_chapters_for_link(
        source_link,
        chapters,
        emit_notifications=emit_notifications,
        updated_series_url=healed_url,
    )


def sync_from_latest_feed(
    source_key: str,
    *,
    pages: int = 1,
    page_size: int = 36,
    emit_notifications: bool = True,
) -> SyncReport:
    """
    Ultra-lightweight passive synchronization: reads the source's latest releases feed (1-2 requests)
    and immediately updates every tracked `SeriesSourceLink` appearing in that feed.
    """
    report = SyncReport()
    sources = ensure_default_sources()
    source = sources.get(source_key) or ScanSource.objects.filter(key=source_key).first()
    if not source or not source.is_enabled:
        return report

    feed_items: List[Dict[str, Any]] = []
    for p in range(1, max(1, int(pages)) + 1):
        try:
            feed_items.extend(fetch_source_latest(source.key, page=p, page_size=page_size))
        except SourceWorkerError as exc:
            source.mark_error(str(exc))
            report.errors.append(f'{source.key} page {p}: {exc}')
            return report

    source.mark_healthy()
    if not feed_items:
        return report

    by_id: Dict[str, Dict[str, Any]] = {}
    by_anilist: Dict[int, Dict[str, Any]] = {}
    for item in feed_items:
        sid = str(item.get('source_series_id') or item.get('base_slug') or item.get('slug') or '').strip()
        if sid:
            by_id[sid] = item
        al_id = item.get('anilist_id')
        if al_id:
            try:
                by_anilist[int(al_id)] = item
            except (TypeError, ValueError):
                pass

    links = SeriesSourceLink.objects.filter(source=source).filter(
        Q(source_series_id__in=list(by_id.keys()))
        | Q(source_base_slug__in=list(by_id.keys()))
        | Q(series__anilist_id__in=list(by_anilist.keys()))
    ).select_related('series', 'source')

    for link in links:
        matched = (
            by_id.get(link.source_series_id)
            or by_id.get(link.source_base_slug)
            or (by_anilist.get(link.series.anilist_id) if link.series.anilist_id else None)
        )
        if not matched:
            continue
        latest_chapters = matched.get('latest_chapters') or []
        if not latest_chapters:
            continue
        report.links_checked += 1
        added, updated, sent = upsert_chapters_for_link(
            link,
            latest_chapters,
            emit_notifications=emit_notifications,
            updated_series_url=str(matched.get('series_url') or '').strip(),
        )
        report.chapters_added += added
        report.chapters_updated += updated
        report.notifications_sent += sent

    return report


def sync_all_active_links(
    *,
    source_key: Optional[str] = None,
    emit_notifications: bool = True,
) -> SyncReport:
    """Full refresh of all `SeriesSourceLink`s belonging to series followed in `en_cours` status."""
    report = SyncReport()
    ensure_default_sources()

    qs = (
        SeriesSourceLink.objects.filter(
            source__is_enabled=True,
            series__user_series__status='en_cours',
        )
        .select_related('series', 'source')
        .distinct()
        .order_by('source__priority', 'last_synced_at')
    )
    if source_key:
        qs = qs.filter(source__key=source_key)

    for link in qs:
        report.links_checked += 1
        try:
            added, updated, sent = sync_series_link(link, emit_notifications=emit_notifications)
            report.chapters_added += added
            report.chapters_updated += updated
            report.notifications_sent += sent
        except SourceWorkerError as exc:
            report.errors.append(f'{link.source.key}/{link.source_series_id}: {exc}')

    return report
