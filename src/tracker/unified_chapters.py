"""
Moteur de « Liste Unifiée Intelligente » (Le Pont FR -> En avance Traduit).

Fusionne pour une série les chapitres disponibles sur ses différentes sources :
- `fr_direct`            : Chapitre disponible en français (ex. AniVerse) — lecture directe immédiate.
- `early_access`         : Chapitre disponible en avance sur une source EN (ex. Asura Scans) alors
                           que la série existe aussi en FR — suite traduite sans attente.
- `exclusive_translated` : Série disponible uniquement sur source EN (absente en FR).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Tuple

from django.utils import timezone

from .models import ChapterRelease, format_chapter_value

TIER_FR_DIRECT = 'fr_direct'
TIER_EARLY_ACCESS = 'early_access'
TIER_EXCLUSIVE_TRANSLATED = 'exclusive_translated'

TIER_BADGE_LABELS = {
    TIER_FR_DIRECT: 'VF',
    TIER_EARLY_ACCESS: 'Traduit en avance',
    TIER_EXCLUSIVE_TRANSLATED: 'Traduit',
}


@dataclass
class UnifiedChapter:
    chapter_number: Decimal
    formatted_number: str
    primary_release: ChapterRelease
    alternate_releases: List[ChapterRelease]
    tier: str
    badge_label: str
    effective_date: Optional[datetime]
    is_new: bool
    is_read: bool
    is_locked: bool

    @property
    def is_direct_fr(self) -> bool:
        return self.tier == TIER_FR_DIRECT

    @property
    def requires_translation(self) -> bool:
        return self.tier != TIER_FR_DIRECT

    @property
    def source_key(self) -> str:
        return self.primary_release.source_link.source.key

    @property
    def source_name(self) -> str:
        return self.primary_release.source_link.source.name

    @property
    def source_language(self) -> str:
        return self.primary_release.source_link.source.language


@dataclass
class UnifiedSeriesOverview:
    series_id: int
    chapters: List[UnifiedChapter] = field(default_factory=list)
    has_fr_source: bool = False
    has_non_fr_source: bool = False
    latest_fr_chapter: Optional[Decimal] = None
    latest_overall_chapter: Optional[Decimal] = None
    latest_chapter_at: Optional[datetime] = None
    latest_two: List[UnifiedChapter] = field(default_factory=list)
    fr_chapters: List[UnifiedChapter] = field(default_factory=list)
    early_access_chapters: List[UnifiedChapter] = field(default_factory=list)
    unread_fr_count: int = 0
    unread_early_count: int = 0

    @property
    def unread_total_count(self) -> int:
        return self.unread_fr_count + self.unread_early_count

    @property
    def is_exclusive_translated(self) -> bool:
        return self.has_non_fr_source and not self.has_fr_source

    @property
    def has_early_access_ahead(self) -> bool:
        return len(self.early_access_chapters) > 0

    def get_chapter(self, chapter_number: Decimal) -> Optional[UnifiedChapter]:
        target = Decimal(str(chapter_number))
        for ch in self.chapters:
            if ch.chapter_number == target:
                return ch
        return None

    def get_neighbors(self, chapter_number: Decimal) -> Tuple[Optional[UnifiedChapter], Optional[UnifiedChapter]]:
        """Return `(prev_chapter, next_chapter)` in ascending reading order, skipping locked releases."""
        target = Decimal(str(chapter_number))
        unlocked_asc = [ch for ch in reversed(self.chapters) if not ch.is_locked]
        prev_ch: Optional[UnifiedChapter] = None
        next_ch: Optional[UnifiedChapter] = None

        for ch in unlocked_asc:
            if ch.chapter_number < target:
                prev_ch = ch
            elif ch.chapter_number > target and next_ch is None:
                next_ch = ch
                break
        return prev_ch, next_ch

    def is_fr_to_translated_bridge(
        self,
        current_chapter: Optional[UnifiedChapter],
        next_chapter: Optional[UnifiedChapter],
    ) -> bool:
        """True at the exact boundary where the user finishes the last FR chapter and continues in Early Access."""
        if current_chapter is None or next_chapter is None:
            return False
        return current_chapter.is_direct_fr and next_chapter.requires_translation

    def next_unread_chapter(self, last_read: Decimal = Decimal('0')) -> Optional[UnifiedChapter]:
        """Return the lowest unlocked chapter strictly above `last_read`."""
        for ch in reversed(self.chapters):
            if not ch.is_locked and ch.chapter_number > last_read:
                return ch
        return None


def _release_sort_priority(release: ChapterRelease) -> Tuple[int, int, int, str]:
    src = release.source_link.source
    return (
        1 if release.is_effectively_locked else 0,
        0 if src.is_french else 1,
        int(src.priority),
        src.key,
    )


def build_unified_overview_from_releases(
    series_id: int,
    releases: Iterable[ChapterRelease],
    *,
    last_chapter_read: Decimal = Decimal('0'),
    now: Optional[datetime] = None,
) -> UnifiedSeriesOverview:
    """Build a complete `UnifiedSeriesOverview` in memory from already-loaded `ChapterRelease` rows."""
    current_now = now or timezone.now()
    new_cutoff = current_now - timedelta(days=ChapterRelease.NEW_WINDOW_DAYS)
    last_read = Decimal(str(last_chapter_read or 0))

    release_list = list(releases)
    if not release_list:
        return UnifiedSeriesOverview(series_id=series_id)

    has_fr_source = any(r.source_link.source.is_french for r in release_list)
    has_non_fr_source = any(not r.source_link.source.is_french for r in release_list)

    by_number: Dict[Decimal, List[ChapterRelease]] = defaultdict(list)
    for rel in release_list:
        by_number[rel.chapter_number].append(rel)

    unified_chapters: List[UnifiedChapter] = []
    for ch_num in sorted(by_number.keys(), reverse=True):
        candidates = sorted(by_number[ch_num], key=_release_sort_priority)
        primary = candidates[0]
        alternates = candidates[1:]

        if primary.source_link.source.is_french:
            tier = TIER_FR_DIRECT
        elif has_fr_source:
            tier = TIER_EARLY_ACCESS
        else:
            tier = TIER_EXCLUSIVE_TRANSLATED

        eff_date = primary.effective_date
        is_new = bool(eff_date and eff_date >= new_cutoff)
        is_read = bool(last_read > 0 and ch_num <= last_read)

        unified_chapters.append(
            UnifiedChapter(
                chapter_number=ch_num,
                formatted_number=format_chapter_value(ch_num),
                primary_release=primary,
                alternate_releases=alternates,
                tier=tier,
                badge_label=TIER_BADGE_LABELS[tier],
                effective_date=eff_date,
                is_new=is_new,
                is_read=is_read,
                is_locked=primary.is_effectively_locked,
            )
        )

    unlocked = [ch for ch in unified_chapters if not ch.is_locked]
    fr_chapters = [ch for ch in unified_chapters if ch.tier == TIER_FR_DIRECT]
    latest_fr = next((ch.chapter_number for ch in fr_chapters if not ch.is_locked), None)
    latest_overall = unlocked[0].chapter_number if unlocked else (
        unified_chapters[0].chapter_number if unified_chapters else None
    )

    # Chapters strictly ahead of the latest available FR chapter (for the bridge UI)
    early_access_chapters = [
        ch
        for ch in unified_chapters
        if ch.tier == TIER_EARLY_ACCESS and (latest_fr is None or ch.chapter_number > latest_fr)
    ]

    latest_two = unlocked[:2] if unlocked else unified_chapters[:2]
    dates = [ch.effective_date for ch in unlocked if ch.effective_date]
    latest_at = max(dates) if dates else None

    unread_fr = sum(1 for ch in unlocked if ch.tier == TIER_FR_DIRECT and not ch.is_read)
    unread_early = sum(1 for ch in unlocked if ch.tier != TIER_FR_DIRECT and not ch.is_read)

    return UnifiedSeriesOverview(
        series_id=series_id,
        chapters=unified_chapters,
        has_fr_source=has_fr_source,
        has_non_fr_source=has_non_fr_source,
        latest_fr_chapter=latest_fr,
        latest_overall_chapter=latest_overall,
        latest_chapter_at=latest_at,
        latest_two=latest_two,
        fr_chapters=fr_chapters,
        early_access_chapters=early_access_chapters,
        unread_fr_count=unread_fr,
        unread_early_count=unread_early,
    )


def build_unified_overviews_for_series_ids(
    series_ids: Iterable[int],
    *,
    last_read_by_series: Optional[Dict[int, Decimal]] = None,
    now: Optional[datetime] = None,
) -> Dict[int, UnifiedSeriesOverview]:
    """
    Batch-load `ChapterRelease` for a set of series in ONE single SQL query (zero N+1)
    and return `{series_id: UnifiedSeriesOverview}`.
    """
    ids = list({int(sid) for sid in series_ids if sid})
    if not ids:
        return {}

    last_read_map = last_read_by_series or {}
    grouped: Dict[int, List[ChapterRelease]] = defaultdict(list)

    qs = (
        ChapterRelease.objects.filter(
            source_link__series_id__in=ids,
            source_link__source__is_enabled=True,
        )
        .select_related('source_link', 'source_link__source')
        .order_by('-chapter_number')
    )
    for rel in qs:
        grouped[rel.source_link.series_id].append(rel)

    current_now = now or timezone.now()
    return {
        sid: build_unified_overview_from_releases(
            sid,
            grouped.get(sid, ()),
            last_chapter_read=last_read_map.get(sid, Decimal('0')),
            now=current_now,
        )
        for sid in ids
    }
