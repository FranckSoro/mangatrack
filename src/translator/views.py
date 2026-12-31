from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import json
import os
import re
import threading

import httpx
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from tracker.models import (
    ChapterRelease,
    ReadingEntry,
    Series,
    TranslationUsageEvent,
    UserSeries,
    format_chapter_value,
)
from tracker.unified_chapters import build_unified_overviews_for_series_ids
from .library_sync import record_chapter_progress, resolve_or_create_user_series, url_series_key
from .models import TranslatedChapter
from .worker_auth import build_translator_token, build_worker_headers


def derive_chapter_url_template(source_url: str, chapter_number) -> str:
    """
    Dérive un modèle d'URL réutilisable (ex. '.../chapter/{chapter}') à partir d'une URL numérique.
    Retourne '' pour les URLs à UUID aléatoire (ex. MangaDex) afin de ne jamais créer de faux liens.
    """
    if not source_url or chapter_number is None:
        return ''
    ch_str = format_chapter_value(chapter_number)
    if not ch_str or ch_str == '0':
        return ''
    escaped = re.escape(ch_str)
    patterns = [
        (rf"((?:/(?:chapter|chapitre|chap|ch|episode|ep))[-_/]){escaped}(?=/|$|\?|#)", r"\g<1>{chapter}"),
        (rf"([?&](?:chapter|ch|ep)=){escaped}(?=&|$)", r"\g<1>{chapter}"),
    ]
    for pat, repl in patterns:
        tpl, count = re.subn(pat, repl, source_url, count=1, flags=re.IGNORECASE)
        if count == 1 and '{chapter}' in tpl:
            return tpl
    return ''


def _sync_series_bridge(
    user_series: UserSeries,
    source_url: str,
    chapter_number,
    source_lang: str,
    target_lang: str,
) -> None:
    """Enregistre automatiquement le lien & modèle d'URL Traducteur sur la série suivie."""
    updated_fields = []
    if source_url:
        user_series.last_source_url = source_url[:1000]
        updated_fields.append('last_source_url')
        tpl = derive_chapter_url_template(source_url, chapter_number)
        if tpl:
            user_series.source_url_template = tpl[:1000]
            updated_fields.append('source_url_template')
    if source_lang:
        user_series.preferred_source_lang = source_lang[:10]
        updated_fields.append('preferred_source_lang')
    if target_lang:
        user_series.preferred_target_lang = target_lang[:10]
        updated_fields.append('preferred_target_lang')
    if updated_fields:
        user_series.save(update_fields=updated_fields)


_REAL_HTTPX_CLIENT = httpx.Client
_WORKER_POOL_LOCK = threading.Lock()
_SHARED_WORKER_CLIENT: httpx.Client | None = None


@contextmanager
def _borrow_worker_client(timeout: httpx.Timeout):
    """
    Reuse a persistent Keep-Alive HTTP connection pool between Django and `translator_service`,
    while remaining 100% transparent when `translator.views.httpx.Client` is mocked in tests.
    """
    global _SHARED_WORKER_CLIENT
    if httpx.Client is not _REAL_HTTPX_CLIENT:
        with httpx.Client(timeout=timeout) as mocked_client:
            yield mocked_client
        return
    if _SHARED_WORKER_CLIENT is None or _SHARED_WORKER_CLIENT.is_closed:
        with _WORKER_POOL_LOCK:
            if _SHARED_WORKER_CLIENT is None or _SHARED_WORKER_CLIENT.is_closed:
                _SHARED_WORKER_CLIENT = _REAL_HTTPX_CLIENT(
                    timeout=timeout,
                    limits=httpx.Limits(max_keepalive_connections=16, max_connections=32, keepalive_expiry=60.0),
                )
    yield _SHARED_WORKER_CLIENT
def _worker_url(path: str) -> str:
    base = (
        os.getenv('TRANSLATOR_SERVICE_URL')
        or getattr(settings, 'TRANSLATOR_SERVICE_URL', 'http://127.0.0.1:8001')
    ).rstrip('/')
    return f"{base}{path}"


def _worker_timeout(read_timeout: float | None = None) -> httpx.Timeout:
    default_read = float(getattr(settings, 'TRANSLATOR_SERVICE_TIMEOUT', 90))
    read_s = float(read_timeout) if read_timeout is not None else default_read
    return httpx.Timeout(connect=10.0, read=read_s, write=25.0, pool=10.0)


def _extract_worker_error(resp: httpx.Response, fallback: str) -> tuple[str, bool]:
    detail = {}
    try:
        detail = resp.json().get('detail', {})
    except Exception:
        pass
    msg = detail.get('message') if isinstance(detail, dict) else str(detail or fallback)
    blocked = bool(detail.get('blocked')) if isinstance(detail, dict) else False
    return msg, blocked


def _proxy_worker_request(
    worker_path: str,
    *,
    json_payload: dict | None = None,
    files: dict | None = None,
    form_data: dict | None = None,
    timeout_msg: str = 'Délai dépassé lors du traitement par le moteur de traduction.',
    subject: str = 'server',
) -> JsonResponse:
    """Proxy unifié (JSON ou multipart) vers `translator_service` avec jeton HMAC et timeouts bornés."""
    headers = build_worker_headers(subject=subject)
    req_kwargs = {'headers': headers} if headers else {}
    timeout = _worker_timeout()
    try:
        with _borrow_worker_client(timeout) as client:
            if json_payload is not None:
                resp = client.post(_worker_url(worker_path), json=json_payload, timeout=timeout, **req_kwargs)
            else:
                resp = client.post(_worker_url(worker_path), files=files, data=form_data, timeout=timeout, **req_kwargs)
    except httpx.ConnectError:
        return JsonResponse(
            {'error': 'Moteur de traduction hors ligne.', 'worker_offline': True},
            status=503,
        )
    except httpx.TimeoutException:
        return JsonResponse({'error': timeout_msg}, status=504)
    except httpx.HTTPError as exc:
        return JsonResponse({'error': f'Erreur de communication avec le moteur : {exc}'}, status=502)

    if resp.status_code >= 400:
        msg, _ = _extract_worker_error(resp, 'Erreur de traduction.')
        return JsonResponse({'error': msg}, status=resp.status_code)

    try:
        return JsonResponse(resp.json())
    except ValueError:
        return JsonResponse(
            {'error': 'Réponse invalide du moteur de traduction (redémarrage en cours, réessayez).'},
            status=502,
        )


def _build_grouped_translation_history(user, user_series_list):
    """
    Regroupe l'historique de traduction par série (trié par dernière activité) pour éviter
    une liste plate infinie quand l'utilisateur enchaîne les chapitres d'un même manga/manhwa.
    """
    recent_entries = list(
        TranslatedChapter.objects.filter(user=user)
        .select_related('series')
        .order_by('-last_opened_at')[:150]
    )
    us_by_series_id = {us.series_id: us for us in user_series_list}

    groups_by_series: dict[int, dict] = {}
    ordered_groups: list[dict] = []
    orphan_chapters: list[TranslatedChapter] = []

    for item in recent_entries:
        if item.series_id and item.series:
            grp = groups_by_series.get(item.series_id)
            if grp is None:
                grp = {
                    'series': item.series,
                    'latest': item,
                    'chapters': [],
                }
                groups_by_series[item.series_id] = grp
                ordered_groups.append(grp)
            grp['chapters'].append(item)
        else:
            orphan_chapters.append(item)

    for grp in ordered_groups:
        series = grp['series']
        latest: TranslatedChapter = grp['latest']
        chapters: list[TranslatedChapter] = grp['chapters']

        # Tri interne du tiroir par numéro de chapitre décroissant puis date d'ouverture
        chapters_sorted = sorted(
            chapters,
            key=lambda c: (
                c.chapter_number is not None,
                c.chapter_number if c.chapter_number is not None else Decimal('-1'),
                c.last_opened_at,
            ),
            reverse=True,
        )
        grp['chapters'] = chapters_sorted[:20]
        grp['chapters_count'] = len(chapters)
        grp['latest_num_display'] = (
            format_chapter_value(latest.chapter_number)
            if latest.chapter_number is not None
            else ''
        )

        # Calcul intelligent du bouton 1-clic « Chapitre suivant → »
        numbered = [c for c in chapters if c.chapter_number is not None]
        next_num_display = ''
        next_translate_url = ''
        if numbered:
            top_entry = max(numbered, key=lambda c: c.chapter_number)
            next_dec = Decimal(int(top_entry.chapter_number) + 1)
            within_total = not series.total_chapters or next_dec <= Decimal(series.total_chapters)
            if within_total:
                us = us_by_series_id.get(series.id)
                tpl = (us.source_url_template if us and '{chapter}' in (us.source_url_template or '') else '')
                if not tpl:
                    tpl = (
                        derive_chapter_url_template(top_entry.source_url, top_entry.chapter_number)
                        or derive_chapter_url_template(latest.source_url, latest.chapter_number)
                    )
                if tpl and '{chapter}' in tpl:
                    next_num_display = format_chapter_value(next_dec)
                    next_translate_url = tpl.replace('{chapter}', next_num_display)

        grp['next_num_display'] = next_num_display
        grp['next_translate_url'] = next_translate_url

    return ordered_groups[:24], orphan_chapters[:15], len(recent_entries)


@login_required
def translator_home(request):
    """Page principale du traducteur de chapitres + lecteur progressif + historique regroupé par série."""
    user_series_list = list(
        UserSeries.objects.filter(user=request.user)
        .select_related('series')
        .order_by('series__title')
    )
    series_groups, orphan_chapters, total_history_count = _build_grouped_translation_history(
        request.user,
        user_series_list,
    )
    extra_series_count = max(0, len(series_groups) - 6)
    prefill_url = request.GET.get('url', '').strip()
    prefill_target = request.GET.get('target', 'fr').strip() or 'fr'
    prefill_source = request.GET.get('source', 'auto').strip() or 'auto'
    prefill_series_id = request.GET.get('series_id', '').strip()
    autostart = request.GET.get('autostart', '').strip() == '1' or bool(prefill_url)
    public_worker = getattr(settings, 'TRANSLATOR_PUBLIC_URL', '').rstrip('/')
    worker_token = build_translator_token(subject=f"u{request.user.id}") if public_worker else ''

    home_config = {
        'translatorPublicUrl': public_worker,
        'translatorAuthToken': worker_token,
        'prefillUrl': prefill_url,
        'autostart': autostart,
        'addSeriesUrl': reverse('tracker:add_series'),
        'urls': {
            'health': f'{public_worker}/health' if public_worker else reverse('translator:api_health'),
            'extract': reverse('translator:api_extract'),
            'translatePage': f'{public_worker}/api/translate-page' if public_worker else reverse('translator:api_translate_page'),
            'useDirectWorker': bool(public_worker),
            'recordUpload': reverse('translator:api_record_upload'),
            'markReadBase': '/translator/history/',
        },
    }

    return render(
        request,
        'translator/home.html',
        {
            'series_groups': series_groups,
            'extra_series_count': extra_series_count,
            'orphan_chapters': orphan_chapters,
            'total_history_count': total_history_count,
            'user_series_list': user_series_list,
            'source_lang_choices': TranslatedChapter.SOURCE_LANG_CHOICES,
            'target_lang_choices': TranslatedChapter.TARGET_LANG_CHOICES,
            'prefill_url': prefill_url,
            'prefill_target': prefill_target,
            'prefill_source': prefill_source,
            'prefill_series_id': prefill_series_id,
            'autostart': autostart,
            'translator_public_url': public_worker,
            'home_config': home_config,
        },
    )


@login_required
def translator_reader(request, history_id):
    """
    Page de lecture dédiée plein écran façon AniVerse (/translator/read/<id>/).
    Conserve le chapitre au rechargement (F5), affiche les chapitres de la série,
    la navigation précédent/suivant et le cache navigateur IndexedDB (zéro stockage serveur).
    """
    chapter = get_object_or_404(
        TranslatedChapter.objects.select_related('series'),
        id=history_id,
        user=request.user,
    )
    if chapter.source_mode != 'url' or not chapter.source_url:
        messages.info(request, "Ce chapitre provenait d'un import local temporaire. Ré-importez les planches pour le relire.")
        return redirect('translator:home')

    user_series = None
    series_chapters = []
    series_synopsis = ''
    series_genres = ''
    if chapter.series_id:
        user_series = (
            UserSeries.objects.filter(user=request.user, series_id=chapter.series_id)
            .select_related('series')
            .prefetch_related('series__genres')
            .first()
        )
        if chapter.series:
            series_synopsis = (chapter.series.synopsis or '').strip()[:380]
            series_genres = ', '.join(chapter.series.genres.values_list('name', flat=True)[:6])
        series_chapters = list(
            TranslatedChapter.objects.filter(
                user=request.user,
                series_id=chapter.series_id,
                source_mode='url',
            ).order_by('-chapter_number', '-last_opened_at')[:100]
        )

    # Liste des planches récemment extraites (passée via json_script sans |safe pour empêcher toute injection XSS)
    cached_extract = cache.get(f"mt_extract:{chapter.id}")
    skip_free = request.GET.get('skip_free', '0') == '1'
    public_worker = getattr(settings, 'TRANSLATOR_PUBLIC_URL', '').rstrip('/')
    worker_token = build_translator_token(subject=f"u{request.user.id}") if public_worker else ''
    # Keep at least 2 in-flight requests so CDN image fetch overlaps with ONNX inference on the worker
    default_conc = 2 if public_worker else (2 if os.getenv('VERCEL') else 4)
    try:
        reader_concurrency = max(1, min(6, int(os.getenv('READER_CONCURRENCY', default_conc))))
    except ValueError:
        reader_concurrency = default_conc

    reader_config = {
        'translatorPublicUrl': public_worker,
        'translatorAuthToken': worker_token,
        'readerConcurrency': reader_concurrency,
        'readMode': 'translated',
        'sourceName': chapter.source_site or '',
        'sourceLanguage': chapter.source_lang,
        'prevReaderUrl': None,
        'nextReaderUrl': None,
        'bridgeInfo': {'isBridge': False},
        'chapterMeta': {
            'historyId': chapter.id,
            'sourceUrl': chapter.source_url,
            'title': chapter.title,
            'sourceLang': chapter.source_lang,
            'targetLang': chapter.target_lang,
            'seriesId': str(chapter.series_id or ''),
            'seriesSynopsis': series_synopsis,
            'seriesGenres': series_genres,
            'skipFreeText': skip_free,
        },
        'urls': {
            'extract': reverse('translator:api_extract'),
            'proxyImage': f'{public_worker}/api/sources/proxy-image' if public_worker else reverse('translator:api_proxy_image'),
            'scanPage': f'{public_worker}/api/scan-page' if public_worker else reverse('translator:api_scan_page'),
            'translateChapter': f'{public_worker}/api/translate-chapter' if public_worker else reverse('translator:api_translate_chapter'),
            'renderPage': f'{public_worker}/api/render-page' if public_worker else reverse('translator:api_render_page'),
            'translatePage': f'{public_worker}/api/translate-page' if public_worker else reverse('translator:api_translate_page'),
            'useDirectWorker': bool(public_worker),
        },
    }

    return render(
        request,
        'translator/reader.html',
        {
            'chapter': chapter,
            'user_series': user_series,
            'series_chapters': series_chapters,
            'unified_chapters': [],
            'alternate_releases': [],
            'read_mode': 'translated',
            'active_release': None,
            'bridge_info': {'isBridge': False},
            'series_synopsis': series_synopsis,
            'series_genres': series_genres,
            'chapter_num_display': format_chapter_value(chapter.chapter_number) if chapter.chapter_number is not None else '',
            'cached_extract': cached_extract,
            'skip_free': skip_free,
            'reader_concurrency': reader_concurrency,
            'translator_public_url': public_worker,
            'reader_config': reader_config,
        },
    )


def _chapter_reader_url(series_slug: str, chapter_number, *, source_key: str = '') -> str:
    url = reverse(
        'read_chapter_slug',
        kwargs={
            'series_slug': series_slug,
            'chapter_num': format_chapter_value(chapter_number),
        },
    )
    if source_key:
        return f"{url}?source={source_key}"
    return url


def _render_chapter_release(request, release: ChapterRelease):
    """Rendu unifié du lecteur hybride pour un `ChapterRelease` donné."""
    if release.is_effectively_locked:
        messages.warning(
            request,
            f"Le chapitre {release.formatted_number} n'est pas encore débloqué pour la lecture.",
        )
        return redirect('tracker:series_detail', slug=release.source_link.series.slug)

    series = release.source_link.series
    source = release.source_link.source
    force_translate = request.GET.get('translate') == '1'
    read_mode = 'direct' if (source.is_french and not force_translate) else 'translated'

    # Rattachement & synchronisation de la progression personnelle (isolation stricte request.user)
    user_series, _ = UserSeries.objects.get_or_create(
        user=request.user,
        series=series,
        defaults={'status': 'en_cours'},
    )
    record_chapter_progress(user_series, release.chapter_number)

    source_lang = (source.language or 'en').lower()[:10]
    target_lang = 'fr' if read_mode == 'direct' else (user_series.preferred_target_lang or 'fr')
    ch_title = f"{series.title} — Chapitre {release.formatted_number}"
    if release.title:
        ch_title = f"{ch_title} : {release.title}"[:255]

    chapter, _ = TranslatedChapter.objects.update_or_create(
        user=request.user,
        source_mode='url',
        source_url=release.chapter_url,
        defaults={
            'series': series,
            'source_site': 'VF' if read_mode == 'direct' else 'Traduction',
            'title': ch_title,
            'chapter_number': release.chapter_number,
            'source_lang': source_lang if source_lang in dict(TranslatedChapter.SOURCE_LANG_CHOICES) else 'auto',
            'target_lang': target_lang if target_lang in dict(TranslatedChapter.TARGET_LANG_CHOICES) else 'fr',
            'marked_as_read': True,
        },
    )

    # Fondation silencieuse de suivi quotidien (zéro blocage, zéro affichage UI pendant le dev)
    if read_mode == 'translated':
        today = timezone.localdate()
        already_logged = TranslationUsageEvent.objects.filter(
            user=request.user,
            series=series,
            chapter_number=release.chapter_number,
            usage_date=today,
        ).exists()
        if not already_logged:
            TranslationUsageEvent.objects.create(
                user=request.user,
                series=series,
                chapter_number=release.chapter_number,
                source_key=source.key,
                source_url=release.chapter_url,
                usage_date=today,
            )

    last_entry = user_series.reading_entries.order_by('-chapter_number').first()
    last_read = last_entry.chapter_number if last_entry else Decimal('0')
    overview = build_unified_overviews_for_series_ids(
        [series.id],
        last_read_by_series={series.id: last_read},
    ).get(series.id)

    current_unified = overview.get_chapter(release.chapter_number) if overview else None
    prev_u, next_u = overview.get_neighbors(release.chapter_number) if overview else (None, None)
    prev_reader_url = (
        _chapter_reader_url(series.slug, prev_u.chapter_number)
        if prev_u
        else None
    )
    next_reader_url = (
        _chapter_reader_url(series.slug, next_u.chapter_number)
        if next_u
        else None
    )

    is_bridge = bool(
        overview
        and read_mode == 'direct'
        and overview.is_fr_to_translated_bridge(current_unified, next_u)
    )
    bridge_info = {
        'isBridge': is_bridge,
        'currentChapterNumber': release.formatted_number,
        'nextChapterNumber': next_u.formatted_number if next_u else '',
        'nextReaderUrl': next_reader_url or '',
        'aheadCount': len(overview.early_access_chapters) if overview else 0,
    }

    alternate_releases = []
    if current_unified:
        for rel in [current_unified.primary_release, *current_unified.alternate_releases]:
            if rel.id != release.id and not rel.is_locked:
                alternate_releases.append(rel)

    series_synopsis = (series.synopsis or '').strip()[:380]
    series_genres = ', '.join(series.genres.values_list('name', flat=True)[:6])
    cached_extract = cache.get(f"mt_extract:{chapter.id}")
    skip_free = request.GET.get('skip_free', '0') == '1'
    public_worker = getattr(settings, 'TRANSLATOR_PUBLIC_URL', '').rstrip('/')
    worker_token = build_translator_token(subject=f"u{request.user.id}") if public_worker else ''
    default_conc = 2 if public_worker else (2 if os.getenv('VERCEL') else 4)
    try:
        reader_concurrency = max(1, min(6, int(os.getenv('READER_CONCURRENCY', default_conc))))
    except ValueError:
        reader_concurrency = default_conc

    reader_config = {
        'translatorPublicUrl': public_worker,
        'translatorAuthToken': worker_token,
        'readerConcurrency': reader_concurrency,
        'readMode': read_mode,
        'sourceLanguage': source.language,
        'prevReaderUrl': prev_reader_url,
        'nextReaderUrl': next_reader_url,
        'bridgeInfo': bridge_info,
        'chapterMeta': {
            'historyId': chapter.id,
            'sourceUrl': release.chapter_url,
            'title': ch_title,
            'sourceLang': chapter.source_lang,
            'targetLang': chapter.target_lang,
            'seriesId': str(series.id),
            'seriesSynopsis': series_synopsis,
            'seriesGenres': series_genres,
            'skipFreeText': skip_free,
        },
        'urls': {
            'extract': reverse('translator:api_extract'),
            'proxyImage': f'{public_worker}/api/sources/proxy-image' if public_worker else reverse('translator:api_proxy_image'),
            'scanPage': f'{public_worker}/api/scan-page' if public_worker else reverse('translator:api_scan_page'),
            'translateChapter': f'{public_worker}/api/translate-chapter' if public_worker else reverse('translator:api_translate_chapter'),
            'renderPage': f'{public_worker}/api/render-page' if public_worker else reverse('translator:api_render_page'),
            'translatePage': f'{public_worker}/api/translate-page' if public_worker else reverse('translator:api_translate_page'),
            'useDirectWorker': bool(public_worker),
        },
    }

    return render(
        request,
        'translator/reader.html',
        {
            'chapter': chapter,
            'user_series': user_series,
            'series_chapters': [],
            'unified_chapters': overview.chapters[:150] if overview else [],
            'alternate_releases': alternate_releases,
            'read_mode': read_mode,
            'active_release': release,
            'bridge_info': bridge_info,
            'series_synopsis': series_synopsis,
            'series_genres': series_genres,
            'chapter_num_display': release.formatted_number,
            'cached_extract': cached_extract,
            'skip_free': skip_free,
            'reader_concurrency': reader_concurrency,
            'translator_public_url': public_worker,
            'reader_config': reader_config,
        },
    )


@login_required
def read_chapter_by_slug(request, series_slug, chapter_num):
    """
    URL lisible et explicite du lecteur : `/read/<series_slug>/chapitre-<num>/`
    Sélectionne automatiquement la source FR (AniVerse) si disponible, sinon la source EN (Asura Scans),
    ou la source explicitement demandée via `?source=<key>`.
    """
    series = get_object_or_404(Series, slug=series_slug)
    try:
        ch_dec = Decimal(str(chapter_num).strip())
    except (InvalidOperation, ValueError):
        messages.error(request, "Numéro de chapitre invalide.")
        return redirect('tracker:series_detail', slug=series.slug)

    qs = (
        ChapterRelease.objects.filter(
            source_link__series=series,
            chapter_number=ch_dec,
            source_link__source__is_enabled=True,
        )
        .select_related('source_link', 'source_link__source', 'source_link__series')
        .prefetch_related('source_link__series__genres')
    )
    preferred_source = (request.GET.get('source') or '').strip().lower()
    release = None
    if preferred_source:
        release = qs.filter(source_link__source__key=preferred_source).first()

    if release is None:
        candidates = list(qs)
        if not candidates:
            messages.warning(request, f"Le chapitre {chapter_num} n'est pas encore disponible pour {series.title}.")
            return redirect('tracker:series_detail', slug=series.slug)
        candidates.sort(
            key=lambda r: (
                1 if r.is_effectively_locked else 0,
                0 if r.source_link.source.is_french else 1,
                int(r.source_link.source.priority),
            )
        )
        release = candidates[0]

    return _render_chapter_release(request, release)


@login_required
def read_chapter_release(request, release_id):
    """Route par ID conservée pour rétrocompatibilité (redirige proprement vers `/read/<slug>/chapitre-<num>/`)."""
    release = get_object_or_404(
        ChapterRelease.objects.select_related(
            'source_link',
            'source_link__source',
            'source_link__series',
        ).prefetch_related('source_link__series__genres'),
        id=release_id,
    )
    target = _chapter_reader_url(
        release.source_link.series.slug,
        release.chapter_number,
        source_key=release.source_link.source.key if request.GET.get('source') else '',
    )
    if request.GET.get('translate') == '1':
        sep = '&' if '?' in target else '?'
        target = f"{target}{sep}translate=1"
    return redirect(target)


@login_required
@require_GET
def api_proxy_source_image(request):
    """Proxy léger (RAM uniquement) vers `/api/sources/proxy-image` du worker pour la lecture directe FR."""
    img_url = (request.GET.get('url') or '').strip()
    referer = (request.GET.get('referer') or '').strip()
    if not img_url:
        return HttpResponse(status=400)

    headers = build_worker_headers(subject=f"u{request.user.id}")
    timeout = _worker_timeout(30.0)
    params = {'url': img_url}
    if referer:
        params['referer'] = referer

    try:
        with _borrow_worker_client(timeout) as client:
            resp = client.get(_worker_url('/api/sources/proxy-image'), params=params, headers=headers, timeout=timeout)
    except httpx.HTTPError:
        return HttpResponse(status=502)

    if resp.status_code >= 400:
        return HttpResponse(status=resp.status_code)

    out = HttpResponse(resp.content, content_type=resp.headers.get('content-type', 'image/jpeg'))
    out['Cache-Control'] = 'private, max-age=3600'
    return out


@login_required
@require_GET
def api_worker_health(request):
    """Vérifie si le microservice de traduction open-source est joignable."""
    timeout = _worker_timeout(15.0)
    try:
        with _borrow_worker_client(timeout) as client:
            resp = client.get(_worker_url('/health'), timeout=timeout)
            if resp.status_code == 200:
                return JsonResponse({'online': True, 'worker': resp.json()})
    except httpx.HTTPError:
        pass
    return JsonResponse(
        {
            'online': False,
            'message': (
                "Le moteur de traduction (translator_service) n'est pas joignable. "
                "Démarrez-le avec : uvicorn translator_service.main:app --port 8001"
            ),
        },
        status=503,
    )


@login_required
@require_POST
def api_extract_chapter(request):
    """
    Demande au microservice d'extraire la liste des planches depuis une URL,
    puis enregistre uniquement les métadonnées dans l'historique (zéro image stockée).
    """
    try:
        body = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Requête JSON invalide.'}, status=400)

    url = (body.get('url') or '').strip()
    source_lang = (body.get('source_lang') or 'auto').strip()
    target_lang = (body.get('target_lang') or 'fr').strip()
    series_id = body.get('series_id')

    if not url:
        return JsonResponse({'error': 'Veuillez coller le lien d’un chapitre.'}, status=400)

    headers = build_worker_headers(subject=f"u{request.user.id}")
    req_kwargs = {'headers': headers} if headers else {}
    timeout = _worker_timeout(45.0)
    try:
        with _borrow_worker_client(timeout) as client:
            resp = client.post(_worker_url('/api/extract'), json={'url': url}, timeout=timeout, **req_kwargs)
    except httpx.ConnectError:
        return JsonResponse(
            {
                'error': (
                    "Impossible de contacter le moteur de traduction local/distant. "
                    "Vérifiez que translator_service est bien lancé."
                ),
                'worker_offline': True,
            },
            status=503,
        )
    except httpx.HTTPError as exc:
        return JsonResponse({'error': f'Erreur réseau avec le moteur : {exc}'}, status=502)

    if resp.status_code >= 400:
        msg, blocked = _extract_worker_error(resp, 'Extraction impossible.')
        return JsonResponse({'error': msg, 'blocked': blocked}, status=resp.status_code)

    data = resp.json()

    ch_num_val = data.get('chapter_number')
    ch_decimal = None
    if ch_num_val is not None and str(ch_num_val).strip() != '':
        try:
            ch_decimal = Decimal(str(ch_num_val))
        except InvalidOperation:
            ch_decimal = None

    resolved_url = data.get('source_url', url)
    raw_title = (data.get('title') or 'Chapitre sans titre')[:255]
    series_title_hint = (data.get('series_title_hint') or '').strip()
    series_page_url = (data.get('series_page_url') or '').strip()

    linked_user_series, auto_added = resolve_or_create_user_series(
        user=request.user,
        chapter_title=raw_title,
        source_url=resolved_url,
        source_lang=source_lang,
        target_lang=target_lang,
        explicit_series_id=series_id,
        series_title_hint=series_title_hint,
        series_page_url=series_page_url,
        chapter_number=ch_decimal,
    )
    linked_series = linked_user_series.series if linked_user_series else None

    progress_updated = False
    if linked_user_series:
        _sync_series_bridge(linked_user_series, resolved_url, ch_decimal, source_lang, target_lang)
        progress_updated = record_chapter_progress(linked_user_series, ch_decimal)
        series_url_k = url_series_key(resolved_url)
        if series_url_k:
            orphan_ids = [
                orphan.id
                for orphan in TranslatedChapter.objects.filter(
                    user=request.user, series__isnull=True, source_mode='url'
                ).only('id', 'source_url')
                if url_series_key(orphan.source_url) == series_url_k
            ]
            if orphan_ids:
                TranslatedChapter.objects.filter(id__in=orphan_ids).update(series=linked_series)

    history_entry, _ = TranslatedChapter.objects.update_or_create(
        user=request.user,
        source_url=resolved_url,
        target_lang=target_lang,
        defaults={
            'series': linked_series,
            'source_mode': 'url',
            'source_site': data.get('source_site', ''),
            'title': raw_title,
            'chapter_number': ch_decimal,
            'source_lang': source_lang,
            'target_lang': target_lang,
            'pages_count': data.get('pages_count', 0),
            'marked_as_read': bool(linked_user_series and ch_decimal is not None and ch_decimal > 0),
        },
    )

    data['history_id'] = history_entry.id
    data['reader_url'] = reverse('translator:reader', args=[history_entry.id])
    data['source_lang'] = source_lang
    data['target_lang'] = target_lang
    data['series_id'] = linked_series.id if linked_series else None
    data['series_slug'] = linked_series.slug if linked_series else None
    data['series_title'] = linked_series.title if linked_series else None
    data['auto_added_to_library'] = auto_added
    data['progress_updated'] = progress_updated

    cache.set(f"mt_extract:{history_entry.id}", data, timeout=1800)
    return JsonResponse(data)


@login_required
@require_POST
def api_record_upload_history(request):
    """Enregistre uniquement la trace d'une session d'import temporaire (aucune image stockée)."""
    try:
        body = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Requête JSON invalide.'}, status=400)

    title = (body.get('title') or 'Planches importées').strip()[:255]
    pages_count = int(body.get('pages_count') or 0)
    source_lang = (body.get('source_lang') or 'auto').strip()
    target_lang = (body.get('target_lang') or 'fr').strip()
    series_id = body.get('series_id')
    chapter_number = body.get('chapter_number')

    linked_series = None
    if series_id:
        user_series = UserSeries.objects.filter(user=request.user, series_id=series_id).select_related('series').first()
        if user_series:
            linked_series = user_series.series

    try:
        ch_num = int(chapter_number) if chapter_number else None
    except (TypeError, ValueError):
        ch_num = None

    entry = TranslatedChapter.objects.create(
        user=request.user,
        series=linked_series,
        source_mode='upload',
        source_url='',
        source_site='Import temporaire',
        title=title,
        chapter_number=ch_num,
        source_lang=source_lang,
        target_lang=target_lang,
        pages_count=max(0, pages_count),
    )
    return JsonResponse({'history_id': entry.id})


@login_required
@require_POST
def api_scan_page(request):
    """Passe 1 : scan OCR + détection de bulles/styles d'une planche (JSON léger, zéro image)."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'JSON invalide.'}, status=400)

    return _proxy_worker_request(
        '/api/scan-page',
        json_payload={
            'image_url': payload.get('image_url', ''),
            'referer': payload.get('referer'),
            'source_lang': payload.get('source_lang', 'auto'),
            'target_lang': payload.get('target_lang'),
            'chapter_title': payload.get('chapter_title'),
            'skip_free_text': bool(payload.get('skip_free_text', False)),
            'bypass_cache': bool(payload.get('bypass_cache', False)),
        },
        timeout_msg="Délai dépassé lors de l'analyse de cette planche.",
        subject=f"u{request.user.id}",
    )


@login_required
@require_POST
def api_translate_chapter(request):
    """Passe 2 : traduit toutes les bulles d'un chapitre en 1 seule requête Groq (repli auto Google)."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'JSON invalide.'}, status=400)

    texts = payload.get('texts')
    if not isinstance(texts, list):
        return JsonResponse({'error': 'Liste de textes manquante.'}, status=400)

    return _proxy_worker_request(
        '/api/translate-chapter',
        json_payload={
            'texts': texts,
            'source_lang': payload.get('source_lang', 'auto'),
            'target_lang': payload.get('target_lang', 'fr'),
            'chapter_title': payload.get('chapter_title'),
            'chapter_session_id': payload.get('chapter_session_id'),
            'series_synopsis': payload.get('series_synopsis'),
            'series_genres': payload.get('series_genres'),
            'previous_context': payload.get('previous_context'),
        },
        timeout_msg='Délai dépassé lors de la traduction du chapitre.',
        subject=f"u{request.user.id}",
    )


@login_required
@require_POST
def api_render_page(request):
    """Passe 3 : effacement et lettrage des bulles déjà traduites sur la planche."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'JSON invalide.'}, status=400)

    return _proxy_worker_request(
        '/api/render-page',
        json_payload={
            'image_url': payload.get('image_url', ''),
            'referer': payload.get('referer'),
            'source_lang': payload.get('source_lang', 'auto'),
            'target_lang': payload.get('target_lang', 'fr'),
            'detected_lang': payload.get('detected_lang', 'en'),
            'skip_free_text': bool(payload.get('skip_free_text', False)),
            'save_cache': bool(payload.get('save_cache', True)),
            'omit_duplicate_original': bool(payload.get('omit_duplicate_original', False)),
            'bubbles': payload.get('bubbles') or [],
        },
        timeout_msg='Délai dépassé lors du rendu de cette planche.',
        subject=f"u{request.user.id}",
    )


@login_required
@require_POST
def api_translate_page(request):
    """
    Proxy éphémère d'une planche vers le microservice de traduction (JSON ou multipart/form-data).
    """
    content_type = request.content_type or ''
    if 'application/json' in content_type:
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({'error': 'JSON invalide.'}, status=400)

        return _proxy_worker_request(
            '/api/translate-page',
            json_payload={
                'image_url': payload.get('image_url', ''),
                'referer': payload.get('referer'),
                'source_lang': payload.get('source_lang', 'auto'),
                'target_lang': payload.get('target_lang', 'fr'),
                'chapter_title': payload.get('chapter_title'),
                'chapter_session_id': payload.get('chapter_session_id'),
                'series_synopsis': payload.get('series_synopsis'),
                'series_genres': payload.get('series_genres'),
                'skip_free_text': bool(payload.get('skip_free_text', False)),
            },
            timeout_msg='Délai dépassé lors de la traduction de cette planche.',
            subject=f"u{request.user.id}",
        )

    uploaded = request.FILES.get('file')
    if not uploaded:
        return JsonResponse({'error': 'Aucune image fournie.'}, status=400)
    if uploaded.size > 15 * 1024 * 1024:
        return JsonResponse({'error': 'Image trop volumineuse (> 15 Mo).'}, status=413)

    return _proxy_worker_request(
        '/api/translate-page',
        files={'file': (uploaded.name, uploaded.read(), uploaded.content_type or 'image/jpeg')},
        form_data={
            'source_lang': request.POST.get('source_lang', 'auto'),
            'target_lang': request.POST.get('target_lang', 'fr'),
            'chapter_title': request.POST.get('chapter_title', ''),
            'chapter_session_id': request.POST.get('chapter_session_id', ''),
            'skip_free_text': request.POST.get('skip_free_text', 'false'),
        },
        timeout_msg='Délai dépassé lors de la traduction de cette planche.',
        subject=f"u{request.user.id}",
    )


@login_required
@require_POST
def mark_translated_as_read(request, history_id):
    """Associe un chapitre traduit à une série de la bibliothèque, enregistre le chapitre lu et mémorise le modèle d'URL."""
    entry = get_object_or_404(TranslatedChapter, id=history_id, user=request.user)

    series_id = request.POST.get('series_id') or (entry.series_id if entry.series_id else None)
    chapter_raw = request.POST.get('chapter_number') or entry.chapter_number

    if not series_id:
        return JsonResponse({'error': 'Sélectionnez une série de votre bibliothèque.'}, status=400)

    try:
        chapter_number = Decimal(str(chapter_raw).strip().replace(',', '.'))
        if chapter_number <= 0:
            raise InvalidOperation
    except (TypeError, ValueError, InvalidOperation):
        return JsonResponse({'error': 'Indiquez un numéro de chapitre valide (> 0).'}, status=400)

    user_series = get_object_or_404(UserSeries, user=request.user, series_id=series_id)
    ReadingEntry.objects.create(user_series=user_series, chapter_number=chapter_number)

    if user_series.series.total_chapters and chapter_number >= Decimal(user_series.series.total_chapters):
        if user_series.status != 'termine':
            user_series.status = 'termine'
            user_series.save(update_fields=['status'])

    _sync_series_bridge(
        user_series,
        entry.source_url,
        chapter_number,
        entry.source_lang,
        entry.target_lang,
    )

    entry.series = user_series.series
    entry.chapter_number = chapter_number
    entry.marked_as_read = True
    entry.save(update_fields=['series', 'chapter_number', 'marked_as_read', 'last_opened_at'])

    ch_label = format_chapter_value(chapter_number)
    return JsonResponse(
        {
            'ok': True,
            'message': f"Chapitre {ch_label} enregistré comme lu pour {user_series.series.title} !",
        }
    )


@login_required
@require_POST
def delete_translated_chapter(request, history_id):
    """Supprime une entrée (ou tout l'historique d'une série si scope=series) de l'historique de traduction."""
    entry = get_object_or_404(TranslatedChapter, id=history_id, user=request.user)
    scope = request.POST.get('scope', 'single')
    if scope == 'series' and entry.series_id:
        deleted_count, _ = TranslatedChapter.objects.filter(
            user=request.user,
            series_id=entry.series_id,
        ).delete()
    else:
        entry.delete()
        deleted_count = 1

    wants_json = (
        request.headers.get('X-Requested-With') == 'fetch'
        or 'application/json' in (request.headers.get('Accept') or '')
    )
    if wants_json:
        return JsonResponse({'ok': True, 'deleted_count': deleted_count})

    messages.success(request, "Entrée supprimée de l'historique de traduction.")
    return redirect('translator:home')
