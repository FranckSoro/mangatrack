from decimal import Decimal, InvalidOperation
import json
import os
import re

import httpx
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from tracker.models import ReadingEntry, Series, UserSeries, format_chapter_value
from .library_sync import record_chapter_progress, resolve_or_create_user_series, url_series_key
from .models import TranslatedChapter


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


def _worker_url(path: str) -> str:
    base = (
        os.getenv('TRANSLATOR_SERVICE_URL')
        or getattr(settings, 'TRANSLATOR_SERVICE_URL', 'http://127.0.0.1:8001')
    ).rstrip('/')
    return f"{base}{path}"


def _worker_timeout() -> float:
    return float(getattr(settings, 'TRANSLATOR_SERVICE_TIMEOUT', 60))


@login_required
def translator_home(request):
    """Page principale du traducteur de chapitres + lecteur progressif + historique."""
    history = TranslatedChapter.objects.filter(user=request.user).select_related('series')[:20]
    user_series_list = (
        UserSeries.objects.filter(user=request.user)
        .select_related('series')
        .order_by('series__title')
    )
    prefill_url = request.GET.get('url', '').strip()
    prefill_target = request.GET.get('target', 'fr').strip() or 'fr'
    prefill_source = request.GET.get('source', 'auto').strip() or 'auto'
    prefill_series_id = request.GET.get('series_id', '').strip()
    autostart = request.GET.get('autostart', '').strip() == '1' or bool(prefill_url)

    return render(
        request,
        'translator/home.html',
        {
            'history': history,
            'user_series_list': user_series_list,
            'source_lang_choices': TranslatedChapter.SOURCE_LANG_CHOICES,
            'target_lang_choices': TranslatedChapter.TARGET_LANG_CHOICES,
            'prefill_url': prefill_url,
            'prefill_target': prefill_target,
            'prefill_source': prefill_source,
            'prefill_series_id': prefill_series_id,
            'autostart': autostart,
            'translator_public_url': getattr(settings, 'TRANSLATOR_PUBLIC_URL', '').rstrip('/'),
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

    # Liste des planches récemment extraites (évite un double appel /api/extract après redirection)
    cached_extract = cache.get(f"mt_extract:{chapter.id}")
    skip_free = request.GET.get('skip_free', '0') == '1'
    public_worker = getattr(settings, 'TRANSLATOR_PUBLIC_URL', '').rstrip('/')
    default_conc = 3 if public_worker else (2 if os.getenv('VERCEL') else 4)
    try:
        reader_concurrency = max(1, min(6, int(os.getenv('READER_CONCURRENCY', default_conc))))
    except ValueError:
        reader_concurrency = default_conc

    return render(
        request,
        'translator/reader.html',
        {
            'chapter': chapter,
            'user_series': user_series,
            'series_chapters': series_chapters,
            'series_synopsis': series_synopsis,
            'series_genres': series_genres,
            'chapter_num_display': format_chapter_value(chapter.chapter_number) if chapter.chapter_number is not None else '',
            'cached_extract_json': json.dumps(cached_extract) if cached_extract else 'null',
            'skip_free': skip_free,
            'reader_concurrency': reader_concurrency,
            'translator_public_url': getattr(settings, 'TRANSLATOR_PUBLIC_URL', '').rstrip('/'),
        },
    )


@login_required
@require_GET
def api_worker_health(request):
    """Vérifie si le microservice de traduction open-source est joignable."""
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(_worker_url('/health'))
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

    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(_worker_url('/api/extract'), json={'url': url})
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
        detail = {}
        try:
            detail = resp.json().get('detail', {})
        except Exception:
            pass
        msg = detail.get('message') if isinstance(detail, dict) else str(detail or 'Extraction impossible.')
        blocked = bool(detail.get('blocked')) if isinstance(detail, dict) else False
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

    # Vérification & synchronisation automatique avec la bibliothèque (ajout auto si absente)
    linked_user_series, auto_added = resolve_or_create_user_series(
        user=request.user,
        chapter_title=raw_title,
        source_url=resolved_url,
        source_lang=source_lang,
        target_lang=target_lang,
        explicit_series_id=series_id,
    )
    linked_series = linked_user_series.series if linked_user_series else None

    progress_updated = False
    if linked_user_series:
        _sync_series_bridge(linked_user_series, resolved_url, ch_decimal, source_lang, target_lang)
        progress_updated = record_chapter_progress(linked_user_series, ch_decimal)
        # Rattacher aussi d'anciens chapitres traduits de la même série (même domaine/slug) encore non liés
        series_url_k = url_series_key(resolved_url)
        if series_url_k:
            for orphan in TranslatedChapter.objects.filter(user=request.user, series__isnull=True, source_mode='url'):
                if url_series_key(orphan.source_url) == series_url_k:
                    orphan.series = linked_series
                    orphan.save(update_fields=['series'])

    # Sauvegarde légère en BDD : métadonnées uniquement, zéro image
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

    # Mettre en cache la liste des planches 30 min pour que /translator/read/<id>/ démarre instantanément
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


def _proxy_worker_json(worker_path: str, payload: dict, timeout_msg: str) -> JsonResponse:
    """Proxy générique JSON vers le microservice de traduction (zéro stockage serveur)."""
    try:
        with httpx.Client(timeout=_worker_timeout()) as client:
            resp = client.post(_worker_url(worker_path), json=payload)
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
        detail = {}
        try:
            detail = resp.json().get('detail', {})
        except Exception:
            pass
        msg = detail.get('message') if isinstance(detail, dict) else str(detail or 'Erreur de traduction.')
        return JsonResponse({'error': msg}, status=resp.status_code)

    try:
        return JsonResponse(resp.json())
    except ValueError:
        return JsonResponse(
            {'error': 'Réponse invalide du moteur de traduction (redémarrage en cours, réessayez).'},
            status=502,
        )


@login_required
@require_POST
def api_scan_page(request):
    """Passe 1 (Option A) : scan OCR + détection de bulles/styles d'une planche (JSON léger, zéro image)."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'JSON invalide.'}, status=400)

    return _proxy_worker_json(
        '/api/scan-page',
        {
            'image_url': payload.get('image_url', ''),
            'referer': payload.get('referer'),
            'source_lang': payload.get('source_lang', 'auto'),
            'target_lang': payload.get('target_lang'),
            'chapter_title': payload.get('chapter_title'),
            'skip_free_text': bool(payload.get('skip_free_text', False)),
            'bypass_cache': bool(payload.get('bypass_cache', False)),
        },
        timeout_msg="Délai dépassé lors de l'analyse de cette planche.",
    )


@login_required
@require_POST
def api_translate_chapter(request):
    """Passe 2 (Option A) : traduit toutes les bulles d'un chapitre en 1 seule requête Groq (repli auto Google)."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'JSON invalide.'}, status=400)

    texts = payload.get('texts')
    if not isinstance(texts, list):
        return JsonResponse({'error': 'Liste de textes manquante.'}, status=400)

    return _proxy_worker_json(
        '/api/translate-chapter',
        {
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
    )


@login_required
@require_POST
def api_render_page(request):
    """Passe 3 (Option A) : effacement et lettrage des bulles déjà traduites sur la planche."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'JSON invalide.'}, status=400)

    return _proxy_worker_json(
        '/api/render-page',
        {
            'image_url': payload.get('image_url', ''),
            'referer': payload.get('referer'),
            'source_lang': payload.get('source_lang', 'auto'),
            'target_lang': payload.get('target_lang', 'fr'),
            'detected_lang': payload.get('detected_lang', 'en'),
            'skip_free_text': bool(payload.get('skip_free_text', False)),
            'save_cache': bool(payload.get('save_cache', True)),
            'bubbles': payload.get('bubbles') or [],
        },
        timeout_msg='Délai dépassé lors du rendu de cette planche.',
    )


@login_required
@require_POST
def api_translate_page(request):
    """
    Proxy éphémère d'une planche vers le microservice de traduction.
    Accepte soit JSON {image_url, referer, source_lang, target_lang},
    soit un fichier uploadé temporairement (multipart/form-data).
    """
    content_type = request.content_type or ''
    timeout = _worker_timeout()

    try:
        with httpx.Client(timeout=timeout) as client:
            if 'application/json' in content_type:
                try:
                    payload = json.loads(request.body.decode('utf-8'))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return JsonResponse({'error': 'JSON invalide.'}, status=400)

                resp = client.post(
                    _worker_url('/api/translate-page'),
                    json={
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
                )
            else:
                uploaded = request.FILES.get('file')
                if not uploaded:
                    return JsonResponse({'error': 'Aucune image fournie.'}, status=400)
                if uploaded.size > 15 * 1024 * 1024:
                    return JsonResponse({'error': 'Image trop volumineuse (> 15 Mo).'}, status=413)

                resp = client.post(
                    _worker_url('/api/translate-page'),
                    files={'file': (uploaded.name, uploaded.read(), uploaded.content_type or 'image/jpeg')},
                    data={
                        'source_lang': request.POST.get('source_lang', 'auto'),
                        'target_lang': request.POST.get('target_lang', 'fr'),
                        'chapter_title': request.POST.get('chapter_title', ''),
                        'chapter_session_id': request.POST.get('chapter_session_id', ''),
                        'skip_free_text': request.POST.get('skip_free_text', 'false'),
                    },
                )
    except httpx.ConnectError:
        return JsonResponse(
            {'error': 'Moteur de traduction hors ligne.', 'worker_offline': True},
            status=503,
        )
    except httpx.TimeoutException:
        return JsonResponse({'error': 'Délai dépassé lors de la traduction de cette planche.'}, status=504)
    except httpx.HTTPError as exc:
        return JsonResponse({'error': f'Erreur de communication avec le moteur : {exc}'}, status=502)

    if resp.status_code >= 400:
        detail = {}
        try:
            detail = resp.json().get('detail', {})
        except Exception:
            pass
        msg = detail.get('message') if isinstance(detail, dict) else str(detail or 'Erreur de traduction.')
        return JsonResponse({'error': msg}, status=resp.status_code)

    try:
        return JsonResponse(resp.json())
    except ValueError:
        return JsonResponse(
            {'error': 'Réponse invalide du moteur de traduction (redémarrage en cours, réessayez).'},
            status=502,
        )


@login_required
@require_POST
def mark_translated_as_read(request, history_id):
    """Associe un chapitre traduit à une série de la bibliothèque, enregistre le chapitre lu (entier ou décimal) et mémorise le modèle d'URL."""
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
    """Supprime une entrée de l'historique des chapitres traduits."""
    entry = get_object_or_404(TranslatedChapter, id=history_id, user=request.user)
    entry.delete()
    messages.success(request, "Entrée supprimée de l'historique de traduction.")
    return redirect('translator:home')
