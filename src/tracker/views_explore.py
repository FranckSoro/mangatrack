"""
Vues « Explorer / Sorties récentes » et liaison multi-sources sur les fiches séries.
Agrège AniVerse (FR direct) et Asura Scans (EN · Traduit / Exclusif) sans stocker aucune image.
"""
from __future__ import annotations

from decimal import Decimal
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from .models import ChapterRelease, ScanSource, Series, SeriesSourceLink, UserSeries
from .source_sync import (
    auto_match_aniverse_by_title,
    auto_match_aniverse_for_series,
    auto_match_asurascans_for_series,
    ensure_default_sources,
    link_series_to_source,
    resolve_or_create_series_from_source_item,
    sync_series_link,
    upsert_chapters_for_link,
)
from .sources_client import SourceWorkerError, fetch_source_latest, search_source


def _build_user_followed_lookup(user):
    user_series = list(
        UserSeries.objects.filter(user=user)
        .select_related('series')
        .prefetch_related('series__source_links__source')
    )
    by_anilist = {}
    by_source_key_id = {}
    for us in user_series:
        if us.series.anilist_id:
            by_anilist[us.series.anilist_id] = us.series
        for lnk in us.series.source_links.all():
            by_source_key_id[(lnk.source.key, lnk.source_series_id)] = us.series
            if lnk.source_base_slug:
                by_source_key_id[(lnk.source.key, lnk.source_base_slug)] = us.series
    return by_anilist, by_source_key_id


@login_required
@require_GET
def explore(request):
    """Onglet « Explorer / Sorties récentes » agrégeant AniVerse (FR) et Asura Scans (EN)."""
    ensure_default_sources()
    sources = list(ScanSource.objects.filter(is_enabled=True).order_by('priority', 'name'))
    source_filter = (request.GET.get('source') or 'all').strip().lower()
    query = (request.GET.get('q') or '').strip()
    try:
        page = max(1, min(10, int(request.GET.get('page', 1))))
    except (TypeError, ValueError):
        page = 1

    target_sources = [s for s in sources if source_filter == 'all' or s.key == source_filter]
    if not target_sources:
        target_sources = sources

    by_anilist, by_source_key_id = _build_user_followed_lookup(request.user)
    known_fr_anilist_ids = set(
        SeriesSourceLink.objects.filter(source__language__istartswith='fr')
        .exclude(series__anilist_id__isnull=True)
        .values_list('series__anilist_id', flat=True)
    )
    known_fr_slugs = set(
        SeriesSourceLink.objects.filter(source__language__istartswith='fr').values_list('source_base_slug', flat=True)
    )

    items = []
    worker_errors = []
    per_source_size = 18 if (len(target_sources) > 1 and not query) else 24

    for src in target_sources:
        try:
            raw_list = (
                search_source(src.key, query, page=page, page_size=per_source_size, subject=f'u{request.user.id}')
                if query
                else fetch_source_latest(src.key, page=page, page_size=per_source_size, subject=f'u{request.user.id}')
            )
            src.mark_healthy()
        except SourceWorkerError as exc:
            src.mark_error(str(exc))
            worker_errors.append('Certaines sorties sont temporairement indisponibles. Réessayez dans quelques instants.')
            continue

        for raw in raw_list:
            sid = str(raw.get('source_series_id') or raw.get('base_slug') or raw.get('slug') or '').strip()
            base_slug = str(raw.get('base_slug') or sid).strip()
            al_id = raw.get('anilist_id')

            followed_series = by_source_key_id.get((src.key, sid)) or by_source_key_id.get((src.key, base_slug))
            if followed_series is None and al_id:
                followed_series = by_anilist.get(int(al_id))

            if src.is_french:
                tier_label = 'VF'
                is_fr = True
            else:
                has_fr_counterpart = bool(
                    (al_id and int(al_id) in known_fr_anilist_ids)
                    or (base_slug and base_slug in known_fr_slugs)
                )
                tier_label = 'Traduit en avance' if has_fr_counterpart else 'Traduit'
                is_fr = False

            raw_chapters = raw.get('latest_chapters') or []
            unlocked_two = [ch for ch in raw_chapters if not ch.get('is_locked')][:2]
            latest_two = unlocked_two or raw_chapters[:2]
            items.append(
                {
                    'source_key': src.key,
                    'source_name': src.name,
                    'source_language': src.language,
                    'is_fr': is_fr,
                    'tier_label': tier_label,
                    'source_series_id': sid,
                    'base_slug': base_slug,
                    'title': raw.get('title') or sid,
                    'series_url': raw.get('series_url') or '',
                    'cover_url': raw.get('cover_url') or '',
                    'series_type': raw.get('series_type') or 'manga',
                    'anilist_id': al_id,
                    'alt_titles': raw.get('alt_titles') or [],
                    'latest_chapters': latest_two,
                    'latest_chapter_at': raw.get('latest_chapter_at') or '',
                    'followed_series': followed_series,
                }
            )

    if source_filter == 'all' and not query:
        items.sort(key=lambda x: x.get('latest_chapter_at') or '', reverse=True)

    return render(
        request,
        'tracker/explore.html',
        {
            'sources': sources,
            'source_filter': source_filter,
            'query': query,
            'page': page,
            'items': items,
            'worker_errors': worker_errors,
        },
    )


@login_required
@require_POST
def explore_follow(request):
    """Importe/relie une œuvre depuis Explorer en 1 clic et l'ajoute à la bibliothèque de l'utilisateur."""
    source_key = (request.POST.get('source_key') or '').strip().lower()
    source = get_object_or_404(ScanSource, key=source_key)

    source_item = {
        'source_series_id': (request.POST.get('source_series_id') or '').strip(),
        'base_slug': (request.POST.get('base_slug') or '').strip(),
        'title': (request.POST.get('title') or '').strip(),
        'series_url': (request.POST.get('series_url') or '').strip(),
        'cover_url': (request.POST.get('cover_url') or '').strip(),
        'series_type': (request.POST.get('series_type') or 'manhwa').strip(),
        'anilist_id': request.POST.get('anilist_id') or None,
    }
    series, link = resolve_or_create_series_from_source_item(
        source_item,
        source=source,
        created_by=request.user,
    )
    _, created = UserSeries.objects.get_or_create(
        user=request.user,
        series=series,
        defaults={'status': 'en_cours'},
    )

    # Synchronise immédiatement les chapitres de la source liée (silencieux si erreur ponctuelle)
    try:
        sync_series_link(link, emit_notifications=False)
    except SourceWorkerError:
        pass

    if request.headers.get('HX-Request'):
        detail_url = reverse('tracker:series_detail', kwargs={'slug': series.slug})
        resp = HttpResponse(
            f'<a href="{detail_url}" class="btn btn-xs bg-emerald-500/20 text-emerald-300 border border-emerald-500/30 rounded-full w-full">✓ Dans ma bibliothèque</a>'
        )
        msg = f'{series.title} ajoutée et synchronisée !' if created else f'{series.title} déjà suivie (source liée).'
        resp['HX-Trigger'] = json.dumps({'showToast': {'message': msg, 'type': 'success'}})
        return resp

    messages.success(request, f'{series.title} a été ajoutée à votre bibliothèque !')
    return redirect('tracker:series_detail', slug=series.slug)


@login_required
@require_POST
def explore_read_chapter(request):
    """Ouvre un chapitre directement depuis Explorer dans le lecteur hybride (sans devoir suivre manuellement avant)."""
    source_key = (request.POST.get('source_key') or '').strip().lower()
    source = get_object_or_404(ScanSource, key=source_key)
    chapter_number = (request.POST.get('chapter_number') or '').strip()
    chapter_url = (request.POST.get('chapter_url') or '').strip()
    source_chapter_id = (request.POST.get('source_chapter_id') or '').strip()
    published_at = (request.POST.get('published_at') or '').strip()

    if not chapter_number or not chapter_url:
        messages.error(request, 'Informations de chapitre incomplètes.')
        return redirect('tracker:explore')

    source_item = {
        'source_series_id': (request.POST.get('source_series_id') or '').strip(),
        'base_slug': (request.POST.get('base_slug') or '').strip(),
        'title': (request.POST.get('title') or '').strip(),
        'series_url': (request.POST.get('series_url') or '').strip(),
        'cover_url': (request.POST.get('cover_url') or '').strip(),
        'series_type': (request.POST.get('series_type') or 'manhwa').strip(),
        'anilist_id': request.POST.get('anilist_id') or None,
    }
    series, link = resolve_or_create_series_from_source_item(
        source_item,
        source=source,
        created_by=request.user,
    )
    upsert_chapters_for_link(
        link,
        [
            {
                'chapter_number': chapter_number,
                'chapter_url': chapter_url,
                'source_chapter_id': source_chapter_id,
                'published_at': published_at,
            }
        ],
        emit_notifications=False,
    )
    release = ChapterRelease.objects.filter(source_link=link, chapter_number=Decimal(chapter_number)).first()
    if release is None:
        messages.error(request, 'Impossible de préparer ce chapitre.')
        return redirect('tracker:series_detail', slug=series.slug)
    return redirect(
        f"{reverse('read_chapter_slug', kwargs={'series_slug': series.slug, 'chapter_num': release.formatted_number})}?source={source.key}"
    )


@login_required
@require_GET
def series_search_sources(request, slug):
    """Recherche HTMX dans AniVerse (FR) et Asura Scans (EN) pour relier une série de la bibliothèque."""
    series = get_object_or_404(Series, slug=slug)
    get_object_or_404(UserSeries, series=series, user=request.user)
    ensure_default_sources()

    q = (request.GET.get('q') or series.title).strip()
    source_key = (request.GET.get('source') or 'all').strip().lower()
    sources = list(ScanSource.objects.filter(is_enabled=True).order_by('priority'))
    if source_key != 'all':
        sources = [s for s in sources if s.key == source_key]

    results = []
    errors = []
    for src in sources:
        try:
            hits = search_source(src.key, q, page=1, page_size=6, subject=f'u{request.user.id}')
            src.mark_healthy()
            for h in hits:
                h['source_name'] = src.name
                h['source_language'] = src.language
                h['is_fr'] = src.is_french
                results.append(h)
        except SourceWorkerError as exc:
            src.mark_error(str(exc))
            errors.append(f'{src.name} : {exc}')

    return render(
        request,
        'tracker/partials/source_search_results.html',
        {
            'series': series,
            'query': q,
            'results': results[:12],
            'errors': errors,
        },
    )


@login_required
@require_POST
def series_link_source(request, slug):
    """Relie une fiche AniVerse ou Asura Scans à une série suivie et synchronise ses chapitres."""
    series = get_object_or_404(Series, slug=slug)
    get_object_or_404(UserSeries, series=series, user=request.user)

    source_key = (request.POST.get('source_key') or '').strip().lower()
    source = get_object_or_404(ScanSource, key=source_key)
    source_series_id = (request.POST.get('source_series_id') or '').strip()
    source_base_slug = (request.POST.get('base_slug') or source_series_id).strip()
    source_url = (request.POST.get('series_url') or '').strip()

    if not source_series_id or not source_url:
        messages.error(request, 'Source invalide.')
        return redirect('tracker:series_detail', slug=series.slug)

    link = link_series_to_source(
        series,
        source,
        source_series_id=source_series_id,
        source_url=source_url,
        source_base_slug=source_base_slug,
    )
    try:
        added, _, _ = sync_series_link(link, emit_notifications=False)
        messages.success(request, f'{source.name} reliée ({added} chapitre(s) chargés).')
    except SourceWorkerError as exc:
        messages.warning(request, f'{source.name} reliée, mais la synchronisation a échoué : {exc}')

    return redirect('tracker:series_detail', slug=series.slug)


@login_required
@require_POST
def series_unlink_source(request, slug, link_id):
    series = get_object_or_404(Series, slug=slug)
    get_object_or_404(UserSeries, series=series, user=request.user)
    link = get_object_or_404(SeriesSourceLink, id=link_id, series=series)
    src_name = link.source.name
    link.delete()
    messages.info(request, f'Source {src_name} dissociée.')
    return redirect('tracker:series_detail', slug=series.slug)


@login_required
@require_POST
def series_sync_now(request, slug):
    """Rafraîchit manuellement les chapitres disponibles sur toutes les sources liées à cette série."""
    series = get_object_or_404(Series, slug=slug)
    get_object_or_404(UserSeries, series=series, user=request.user)
    ensure_default_sources()

    # Auto-détection complète AniVerse (FR) et Asura Scans (EN) si non encore reliées
    if not series.source_links.filter(source__key='aniverse').exists():
        try:
            matched = auto_match_aniverse_for_series([series]) if series.anilist_id else 0
            if not matched:
                auto_match_aniverse_by_title(series)
        except SourceWorkerError:
            pass

    if not series.source_links.filter(source__key='asurascans').exists():
        try:
            auto_match_asurascans_for_series(series)
        except SourceWorkerError:
            pass

    links = list(series.source_links.filter(source__is_enabled=True).select_related('source'))
    if not links:
        messages.info(request, "Aucun chapitre disponible pour cette série pour le moment. Vous pouvez traduire un lien externe dans le Traducteur.")
        return redirect('tracker:series_detail', slug=series.slug)

    total_added = 0
    errors = []
    for link in links:
        try:
            added, _, _ = sync_series_link(link, emit_notifications=True)
            total_added += added
        except SourceWorkerError:
            errors.append('Actualisation partiellement indisponible, réessayez plus tard.')

    if total_added > 0:
        messages.success(request, f'Mise à jour terminée : {total_added} nouveau(x) chapitre(s) détecté(s) !')
    elif not errors:
        messages.info(request, 'Tous les chapitres sont déjà à jour.')
    if errors:
        messages.warning(request, ' ; '.join(errors))

    return redirect('tracker:series_detail', slug=series.slug)
