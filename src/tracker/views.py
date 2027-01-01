from decimal import Decimal, InvalidOperation
import json
from datetime import timedelta

from django.shortcuts import render, get_object_or_404, redirect
from django.http import HttpResponse
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login
from django.contrib.auth.forms import UserCreationForm, PasswordChangeForm, PasswordResetForm
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.models import User
from django.contrib.auth.views import PasswordResetConfirmView
from django.db.models import Count, Avg, F, Max
from django.db.models.functions import Coalesce
from django.contrib import messages
from django.core.paginator import Paginator
from django import forms
from django.conf import settings
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_POST

from .models import (
    ChapterRelease,
    Series,
    UserSeries,
    ReadingEntry,
    Genre,
    ReadingSite,
    Notification,
    NotificationPreference,
    ScanSource,
    SeriesSourceLink,
    format_chapter_value,
)
from .unified_chapters import build_unified_overviews_for_series_ids
from .anilist import search_anilist_manga, fetch_anilist_media
from .forms import (
    SeriesForm,
    UserSeriesForm,
    ReadingEntryForm,
)
from .utils import create_chapter_notifications
from .views_account import (
    CustomPasswordResetConfirmView,
    CustomUserCreationForm,
    change_password,
    delete_account,
    edit_profile,
    password_reset_request,
    profile,
    register,
)
from .views_community import (
    add_site,
    delete_site,
    edit_site,
    list_sites,
    mark_all_notifications_read,
    mark_notification_read,
    notifications_dropdown,
    notifications_list,
)


@login_required
def dashboard(request):
    """Tableau de bord avec statistiques"""
    user = request.user

    # Statistiques globales
    total_series = UserSeries.objects.filter(user=user).count()
    total_chapters_read = ReadingEntry.objects.filter(
        user_series__user=user
    ).count()

    # Séries par statut
    status_stats = UserSeries.objects.filter(user=user).values('status').annotate(
        count=Count('id')
    )

    # Score moyen
    avg_score = UserSeries.objects.filter(
        user=user, score__isnull=False
    ).aggregate(avg=Avg('score'))['avg']

    # Activité récente
    recent_entries = list(
        ReadingEntry.objects.filter(user_series__user=user)
        .select_related('user_series__series')[:6]
    )

    # Séries en cours (pour carrousel "Reprendre la lecture" trié par dernière activité)
    ongoing_series = list(
        UserSeries.objects.filter(user=user, status='en_cours')
        .select_related('series')
        .annotate(
            last_chapter=Max('reading_entries__chapter_number'),
            last_activity=Coalesce(Max('reading_entries__read_at'), F('added_at')),
        )
        .order_by('-last_activity')[:10]
    )

    # Favoris
    favorites = list(
        UserSeries.objects.filter(user=user, is_favorite=True)
        .select_related('series')
        .annotate(last_chapter=Max('reading_entries__chapter_number'))[:6]
    )

    # Série Spotlight pour le Hero (dernière lue, sinon première en cours ou premier favori)
    spotlight_series = None
    spotlight_chapter = Decimal('0')
    spotlight_next_chapter = Decimal('1')
    spotlight_next_translate_url = None
    if recent_entries:
        spotlight_series = recent_entries[0].user_series
        spotlight_chapter = recent_entries[0].chapter_number
    elif ongoing_series:
        spotlight_series = ongoing_series[0]
        spotlight_chapter = ongoing_series[0].last_chapter or Decimal('0')
    elif favorites:
        spotlight_series = favorites[0]
        spotlight_chapter = favorites[0].last_chapter or Decimal('0')

    if spotlight_series:
        spotlight_next_chapter = spotlight_series.next_chapter_number(spotlight_chapter)
        spotlight_next_translate_url = spotlight_series.resolve_next_chapter_url(spotlight_chapter)

    # Enrichissement multi-sources en 1 seule requête SQL (zéro N+1)
    dash_series_ids = {item.series_id for item in ongoing_series}
    last_read_map = {item.series_id: (item.last_chapter or Decimal('0')) for item in ongoing_series}
    if spotlight_series:
        dash_series_ids.add(spotlight_series.series_id)
        last_read_map[spotlight_series.series_id] = spotlight_chapter
    overviews = build_unified_overviews_for_series_ids(dash_series_ids, last_read_by_series=last_read_map)
    for item in ongoing_series:
        item.unified_overview = overviews.get(item.series_id)

    spotlight_next_release = None
    if spotlight_series and spotlight_series.series_id in overviews:
        spotlight_next_release = overviews[spotlight_series.series_id].next_unread_chapter(spotlight_chapter)

    context = {
        'total_series': total_series,
        'total_chapters_read': total_chapters_read,
        'status_stats': {s['status']: s['count'] for s in status_stats},
        'avg_score': round(avg_score, 1) if avg_score else None,
        'recent_entries': recent_entries,
        'ongoing_series': ongoing_series,
        'favorites': favorites,
        'spotlight_series': spotlight_series,
        'spotlight_chapter': spotlight_chapter,
        'spotlight_next_chapter': spotlight_next_chapter,
        'spotlight_next_translate_url': spotlight_next_translate_url,
        'spotlight_next_release': spotlight_next_release,
    }

    return render(request, 'tracker/dashboard.html', context)


@login_required
def library(request):
    """Bibliothèque de l'utilisateur avec filtres"""
    user = request.user

    queryset = UserSeries.objects.filter(user=user).select_related('series')

    # Filtres
    status = request.GET.get('status')
    if status:
        queryset = queryset.filter(status=status)

    if request.GET.get('favorites') == 'on':
        queryset = queryset.filter(is_favorite=True)

    series_type = request.GET.get('type')
    if series_type:
        queryset = queryset.filter(series__series_type=series_type)

    # Recherche
    search = request.GET.get('search')
    if search:
        queryset = queryset.filter(series__title__icontains=search)

    # Annotation du dernier chapitre lu, dernière activité et dernière sortie source
    queryset = queryset.annotate(
        last_chapter=Max('reading_entries__chapter_number'),
        last_activity=Coalesce(Max('reading_entries__read_at'), F('added_at')),
        latest_source_chapter=Max('series__source_links__latest_chapter_number'),
        latest_source_at=Max('series__source_links__latest_chapter_at'),
    )

    if request.GET.get('updates') == 'on':
        queryset = queryset.filter(latest_source_chapter__isnull=False).filter(
            latest_source_chapter__gt=Coalesce(F('last_chapter'), Decimal('0'))
        )

    # Tri (par défaut : dernière activité — toute série lue ou traduite remonte immédiatement en 1re position)
    sort = request.GET.get('sort')
    if sort == '-latest_release':
        queryset = queryset.order_by(F('latest_source_at').desc(nulls_last=True), '-last_activity')
    elif sort == 'title':
        queryset = queryset.order_by('series__title')
    elif sort == '-title':
        queryset = queryset.order_by('-series__title')
    elif sort == '-added_at':
        queryset = queryset.order_by('-added_at')
    elif sort == 'added_at':
        queryset = queryset.order_by('added_at')
    elif sort == '-score':
        queryset = queryset.order_by('-score')
    elif sort == 'score':
        queryset = queryset.order_by('score')
    else:
        queryset = queryset.order_by('-last_activity', '-added_at')

    # Pagination (24 séries par page = 4 lignes complètes sur desktop)
    paginator = Paginator(queryset, 24)
    page = request.GET.get('page')
    user_series_list = paginator.get_page(page)

    # Charge les 2 derniers chapitres + badges FR/En avance en 1 seule requête SQL pour la page
    page_items = list(user_series_list.object_list)
    page_overviews = build_unified_overviews_for_series_ids(
        [us.series_id for us in page_items],
        last_read_by_series={us.series_id: (us.last_chapter or Decimal('0')) for us in page_items},
    )
    for us in page_items:
        us.unified_overview = page_overviews.get(us.series_id)

    context = {
        'user_series_list': user_series_list,
        'status_choices': UserSeries.STATUS_CHOICES,
        'type_choices': Series.SERIES_TYPE_CHOICES,
    }

    return render(request, 'tracker/library.html', context)


@login_required
def add_series(request):
    """Ajouter une nouvelle série (recherche 1-clic AniList/Catalogue ou création manuelle)."""
    prefill_query = request.GET.get('q', '').strip()
    if request.method == 'POST':
        form = SeriesForm(request.POST, request.FILES)
        if form.is_valid():
            series = form.save(commit=False)
            series.created_by = request.user
            series.save()
            form.save_m2m()

            UserSeries.objects.get_or_create(
                user=request.user,
                series=series,
                defaults={'status': 'en_cours'},
            )

            messages.success(request, f"{series.title} a été ajoutée à votre bibliothèque !")
            return redirect('tracker:series_detail', slug=series.slug)
    else:
        form = SeriesForm(initial={'title': prefill_query} if prefill_query else None)

    return render(
        request,
        'tracker/series_form.html',
        {'form': form, 'action': 'add', 'prefill_query': prefill_query},
    )


@login_required
@require_GET
def search_catalog(request):
    """Recherche HTMX instantanée dans le catalogue local MangaTrack + AniList GraphQL."""
    q = (request.GET.get('q') or '').strip()
    if len(q) < 2:
        return render(request, 'tracker/partials/catalog_search_results.html', {'query': q, 'results': []})

    user_series_ids = set(
        UserSeries.objects.filter(user=request.user).values_list('series_id', flat=True)
    )
    user_anilist_ids = set(
        UserSeries.objects.filter(user=request.user, series__anilist_id__isnull=False)
        .values_list('series__anilist_id', flat=True)
    )

    results = []
    seen_anilist = set()

    # 1. Catalogue local partagé MangaTrack (instantané, zéro requête réseau)
    local_matches = Series.objects.filter(title__icontains=q).prefetch_related('genres')[:6]
    for s in local_matches:
        if s.anilist_id:
            seen_anilist.add(s.anilist_id)
        results.append({
            'source': 'local',
            'series_id': s.id,
            'series_slug': s.slug,
            'anilist_id': s.anilist_id,
            'title': s.title,
            'alt_title': '',
            'series_type_label': s.get_series_type_display(),
            'author': s.author or 'Auteur inconnu',
            'total_chapters': s.total_chapters,
            'cover_url': s.cover_url or '',
            'genres': [g.name for g in s.genres.all()[:4]],
            'in_library': (s.id in user_series_ids) or (s.anilist_id in user_anilist_ids if s.anilist_id else False),
        })

    # 2. API publique gratuite AniList GraphQL (avec cache 10 min) + jointure locale en 1 seule requête SQL
    anilist_candidates = []
    for item in search_anilist_manga(q, per_page=10):
        aid = item['anilist_id']
        if aid in seen_anilist:
            continue
        seen_anilist.add(aid)
        anilist_candidates.append(item)

    local_by_aid = {}
    if anilist_candidates:
        local_by_aid = {
            s.anilist_id: s
            for s in Series.objects.filter(
                anilist_id__in=[it['anilist_id'] for it in anilist_candidates]
            ).only('id', 'slug', 'anilist_id')
        }

    for item in anilist_candidates:
        aid = item['anilist_id']
        existing_local = local_by_aid.get(aid)
        results.append({
            'source': 'anilist',
            'series_id': existing_local.id if existing_local else None,
            'series_slug': existing_local.slug if existing_local else None,
            'anilist_id': aid,
            'title': item['title'],
            'alt_title': item.get('alt_title', ''),
            'series_type_label': item['series_type_label'],
            'author': item['author'],
            'total_chapters': item['total_chapters'],
            'cover_url': item['cover_url'],
            'genres': item['genres'][:4],
            'in_library': (aid in user_anilist_ids) or (existing_local.id in user_series_ids if existing_local else False),
        })

    return render(
        request,
        'tracker/partials/catalog_search_results.html',
        {'query': q, 'results': results[:12]},
    )


@login_required
@require_POST
def import_catalog_series(request):
    """Ajoute en 1 clic une série depuis le catalogue local ou AniList (zéro doublon, zéro upload S3)."""
    series_id = request.POST.get('series_id')
    anilist_id_raw = request.POST.get('anilist_id')
    series = None

    if series_id:
        series = Series.objects.filter(pk=series_id).first()

    if series is None and anilist_id_raw:
        try:
            aid = int(anilist_id_raw)
        except (TypeError, ValueError):
            aid = None

        if aid:
            series = Series.objects.filter(anilist_id=aid).first()
            if series is None:
                media = fetch_anilist_media(aid)
                if not media:
                    if request.headers.get('HX-Request'):
                        resp = render(
                            request,
                            'tracker/partials/catalog_import_button.html',
                            {'error': 'Impossible de récupérer la fiche AniList.'},
                        )
                        resp['HX-Trigger'] = json.dumps({
                            'showToast': {'message': 'Erreur AniList, réessayez.', 'type': 'error'}
                        })
                        return resp
                    messages.error(request, "Impossible de récupérer cette série depuis AniList.")
                    return redirect('tracker:add_series')

                series = Series.objects.create(
                    title=media['title'],
                    series_type=media['series_type'],
                    author=media['author'],
                    cover_external_url=media['cover_url'],
                    banner_url=media['banner_url'],
                    synopsis=media['synopsis'],
                    anilist_id=aid,
                    total_chapters=media['total_chapters'],
                    created_by=request.user,
                )
                for g_name in media.get('genres', []):
                    g_slug = slugify(g_name)
                    if not g_slug:
                        continue
                    genre_obj, _ = Genre.objects.get_or_create(
                        slug=g_slug,
                        defaults={'name': g_name[:100]},
                    )
                    series.genres.add(genre_obj)

    if series is None:
        messages.error(request, "Série introuvable.")
        return redirect('tracker:add_series')

    user_series, created = UserSeries.objects.get_or_create(
        user=request.user,
        series=series,
        defaults={'status': 'en_cours'},
    )

    if request.headers.get('HX-Request'):
        resp = render(
            request,
            'tracker/partials/catalog_import_button.html',
            {'added': True, 'series': series},
        )
        msg = f"{series.title} ajoutée à votre bibliothèque !" if created else f"{series.title} est déjà dans votre bibliothèque."
        resp['HX-Trigger'] = json.dumps({'showToast': {'message': msg, 'type': 'success'}})
        return resp

    messages.success(request, f"{series.title} a été ajoutée à votre bibliothèque !")
    return redirect('tracker:series_detail', slug=series.slug)


@login_required
def series_detail(request, slug):
    """Détail d'une série dans la bibliothèque"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series').prefetch_related('series__genres'),
        series=series,
        user=request.user
    )

    # Dernier chapitre lu
    last_entry = user_series.reading_entries.order_by('-chapter_number').first()
    last_chapter = last_entry.chapter_number if last_entry else Decimal('0')

    # Chapitres déjà traduits pour cette série (cliquables -> lecteur dédié /translator/read/<id>/)
    from translator.models import TranslatedChapter
    translated_chapters = list(
        TranslatedChapter.objects.filter(
            user=request.user,
            series=series,
            source_mode='url',
        ).order_by('-chapter_number', '-last_opened_at')[:100]
    )
    latest_translated_chapter = translated_chapters[0] if translated_chapters else None

    # Sources liées + Liste Unifiée Intelligente (FR direct + En avance · Traduit)
    source_links = list(
        series.source_links.select_related('source').order_by('source__priority', 'source__name')
    )
    unified_overview = build_unified_overviews_for_series_ids(
        [series.id],
        last_read_by_series={series.id: last_chapter},
    ).get(series.id)
    next_unread_unified = unified_overview.next_unread_chapter(last_chapter) if unified_overview else None
    at_latest = bool(
        unified_overview and unified_overview.chapters and next_unread_unified is None
    )

    # Historique récent (pagination)
    history = user_series.reading_entries.order_by('-read_at')[:20]

    # Formulaire pour ajout rapide de chapitre
    chapter_form = ReadingEntryForm()

    context = {
        'user_series': user_series,
        'last_chapter': last_chapter,
        'next_chapter': user_series.next_chapter_number(last_chapter),
        'next_translate_url': user_series.resolve_next_chapter_url(last_chapter),
        'translated_chapters': translated_chapters,
        'latest_translated_chapter': latest_translated_chapter,
        'source_links': source_links,
        'unified_overview': unified_overview,
        'next_unread_unified': next_unread_unified,
        'at_latest': at_latest,
        'status_choices': UserSeries.STATUS_CHOICES,
        'score_range': range(1, 11),
        'history': history,
        'chapter_form': chapter_form,
    }

    return render(request, 'tracker/series_detail.html', context)


@login_required
def edit_user_series(request, slug):
    """Éditer une série dans la bibliothèque"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )

    if request.method == 'POST':
        form = UserSeriesForm(request.POST, instance=user_series)
        if form.is_valid():
            form.save()
            messages.success(request, "Votre bibliothèque a été mise à jour !")
            return redirect('tracker:series_detail', slug=slug)
    else:
        form = UserSeriesForm(instance=user_series)

    return render(request, 'tracker/series_form.html', {'form': form, 'user_series': user_series, 'action': 'edit'})


@login_required
def edit_series(request, slug):
    """Éditer les informations de la série (y compris la couverture)"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )

    if series.created_by != request.user and not request.user.is_superuser:
        messages.error(request, "Vous n'avez pas la permission de modifier les informations partagées de cette série.")
        return redirect('tracker:series_detail', slug=slug)

    if request.method == 'POST':
        old_chapters = series.total_chapters
        form = SeriesForm(request.POST, request.FILES, instance=series)
        if form.is_valid():
            form.save()
            new_chapters = series.total_chapters

            # Déclencher les notifications si le nombre de chapitres a augmenté
            create_chapter_notifications(series, old_chapters, new_chapters)

            messages.success(request, f"Les informations de {series.title} ont été mises à jour !")
            return redirect('tracker:series_detail', slug=slug)
    else:
        form = SeriesForm(instance=series)

    return render(request, 'tracker/series_form.html', {'form': form, 'user_series': user_series, 'action': 'edit_series'})


@login_required
def delete_user_series(request, slug):
    """Supprimer une série de la bibliothèque"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )

    if request.method == 'POST':
        series_title = user_series.series.title
        user_series.delete()
        messages.success(request, f"{series_title} a été supprimée de votre bibliothèque.")
        return redirect('tracker:library')

    return render(request, 'tracker/series_confirm_delete.html', {'user_series': user_series})


@login_required
def toggle_favorite(request, slug):
    """Bascule le statut de favori d'une série"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )

    if request.method == 'POST':
        user_series.is_favorite = not user_series.is_favorite
        user_series.save()

        if request.headers.get('HX-Request'):
            style = request.GET.get('style', 'card')
            context = {'user_series': user_series}
            if style == 'detail':
                return render(request, 'tracker/partials/favorite_button_detail.html', context)
            return render(request, 'tracker/partials/favorite_button_card.html', context)

    return redirect('tracker:series_detail', slug=slug)


def _auto_complete_if_finished(user_series: UserSeries, chapter_number: Decimal) -> bool:
    """Passe automatiquement la série en 'Terminé' si total_chapters est atteint."""
    total = user_series.series.total_chapters
    if total and chapter_number >= Decimal(total) and user_series.status != 'termine':
        user_series.status = 'termine'
        user_series.save(update_fields=['status'])
        return True
    return False


@login_required
def add_chapter(request, slug):
    """Ajouter un chapitre lu (entier ou décimal ex. 12.5)."""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )

    last_entry = user_series.reading_entries.order_by('-chapter_number').first()
    last_chapter = last_entry.chapter_number if last_entry else Decimal('0')

    if request.method == 'POST':
        form = ReadingEntryForm(request.POST)
        if form.is_valid():
            entry = form.save(commit=False)
            entry.user_series = user_series
            entry.save()

            auto_finished = _auto_complete_if_finished(user_series, entry.chapter_number)

            last_entry = user_series.reading_entries.order_by('-chapter_number').first()
            last_chapter = last_entry.chapter_number if last_entry else Decimal('0')
            history = user_series.reading_entries.order_by('-read_at')[:20]
            ch_label = format_chapter_value(entry.chapter_number)

            if request.headers.get('HX-Request'):
                context = {
                    'user_series': user_series,
                    'last_chapter': last_chapter,
                    'next_chapter': user_series.next_chapter_number(last_chapter),
                    'history': history,
                    'chapter_form': ReadingEntryForm(),
                }
                response = render(request, 'tracker/partials/add_chapter_response.html', context)
                msg = f"Chapitre {ch_label} enregistré — Série marquée Terminée !" if auto_finished else f"Chapitre {ch_label} enregistré !"
                response['HX-Trigger'] = json.dumps({"showToast": {"message": msg, "type": "success"}})
                return response

            messages.success(request, f"Chapitre {ch_label} enregistré !")
            return redirect('tracker:series_detail', slug=slug)
        else:
            if request.headers.get('HX-Request'):
                context = {
                    'user_series': user_series,
                    'chapter_form': form,
                    'last_chapter': last_chapter,
                    'next_chapter': user_series.next_chapter_number(last_chapter),
                }
                response = render(request, 'tracker/partials/add_chapter_error.html', context)
                response['HX-Trigger'] = json.dumps({
                    "showToast": {"message": "Numéro de chapitre invalide.", "type": "error"}
                })
                return response

    return redirect('tracker:series_detail', slug=slug)


@login_required
@require_POST
def quick_chapter(request, slug):
    """Incrément +1 instantané (ou saut rapide) via HTMX depuis Bibliothèque, Dashboard ou Fiche Série."""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user,
    )

    last_entry = user_series.reading_entries.order_by('-chapter_number').first()
    last_chapter = last_entry.chapter_number if last_entry else Decimal('0')

    raw_ch = (request.POST.get('chapter_number') or '').strip().replace(',', '.')
    if raw_ch:
        try:
            new_chapter = Decimal(raw_ch)
            if new_chapter <= 0:
                raise InvalidOperation
        except InvalidOperation:
            return redirect('tracker:series_detail', slug=slug)
    else:
        # Auto +1 : ne marquer « lu » que si un vrai chapitre suivant existe dans la grille unifiée.
        unified = build_unified_overviews_for_series_ids(
            [series.id],
            last_read_by_series={series.id: last_chapter},
        ).get(series.id)
        next_release = unified.next_unread_chapter(last_chapter) if unified else None
        if unified and unified.chapters and next_release is None:
            # Déjà à jour : aucun chapitre au-delà du dernier lu → on évite de créer un chapitre fantôme.
            msg = 'Déjà à jour — aucun nouveau chapitre disponible.'
            if request.headers.get('HX-Request'):
                resp = HttpResponse(status=204)
                resp['HX-Trigger'] = json.dumps({'showToast': {'message': msg, 'type': 'info'}})
                return resp
            messages.info(request, msg)
            return redirect('tracker:series_detail', slug=slug)
        new_chapter = next_release.chapter_number if next_release else user_series.next_chapter_number(last_chapter)

    # Protection anti-double-clic (5 secondes)
    recent_dup = user_series.reading_entries.filter(
        chapter_number=new_chapter,
        read_at__gte=timezone.now() - timedelta(seconds=5),
    ).first()
    if not recent_dup:
        ReadingEntry.objects.create(user_series=user_series, chapter_number=new_chapter)

    auto_finished = _auto_complete_if_finished(user_series, new_chapter)

    last_entry = user_series.reading_entries.order_by('-chapter_number').first()
    last_chapter = last_entry.chapter_number if last_entry else new_chapter
    ch_label = format_chapter_value(new_chapter)
    toast_msg = (
        f"{series.title} · Ch. {ch_label} (Terminé !)"
        if auto_finished
        else f"{series.title} · Ch. {ch_label} lu !"
    )

    target = request.GET.get('target', 'card')
    if request.headers.get('HX-Request'):
        if target == 'detail':
            history = user_series.reading_entries.order_by('-read_at')[:20]
            resp = render(
                request,
                'tracker/partials/add_chapter_response.html',
                {
                    'user_series': user_series,
                    'last_chapter': last_chapter,
                    'next_chapter': user_series.next_chapter_number(last_chapter),
                    'history': history,
                    'chapter_form': ReadingEntryForm(),
                },
            )
        elif target == 'hero':
            resp = render(
                request,
                'tracker/partials/dashboard_hero_progress.html',
                {
                    'spotlight_series': user_series,
                    'spotlight_chapter': last_chapter,
                    'spotlight_next_chapter': user_series.next_chapter_number(last_chapter),
                    'spotlight_next_translate_url': user_series.resolve_next_chapter_url(last_chapter),
                },
            )
        else:
            # 'card' (Library poster card)
            user_series.last_chapter = last_chapter
            resp = render(
                request,
                'tracker/partials/library_card_chapter.html',
                {'user_series': user_series},
            )
        resp['HX-Trigger'] = json.dumps({'showToast': {'message': toast_msg, 'type': 'success'}})
        return resp

    messages.success(request, toast_msg)
    return redirect('tracker:series_detail', slug=slug)


@login_required
@require_POST
def quick_meta(request, slug):
    """Mise à jour 1-clic du statut ou de la note (1..10) directement sur la Fiche Série."""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user,
    )

    toast_msg = "Mise à jour enregistrée."
    if 'status' in request.POST:
        new_status = request.POST.get('status', '')
        valid_statuses = {k for k, _ in UserSeries.STATUS_CHOICES}
        if new_status in valid_statuses:
            user_series.status = new_status
            user_series.save(update_fields=['status'])
            toast_msg = f"Statut : {user_series.get_status_display()}"
    elif 'score' in request.POST:
        raw_score = (request.POST.get('score') or '').strip()
        if raw_score == '':
            user_series.score = None
            user_series.save(update_fields=['score'])
            toast_msg = "Note retirée."
        else:
            try:
                val = int(raw_score)
                if 1 <= val <= 10:
                    user_series.score = val
                    user_series.save(update_fields=['score'])
                    toast_msg = f"Note enregistrée : {val}/10"
            except ValueError:
                pass

    if request.headers.get('HX-Request'):
        resp = render(
            request,
            'tracker/partials/series_quick_meta.html',
            {
                'user_series': user_series,
                'status_choices': UserSeries.STATUS_CHOICES,
                'score_range': range(1, 11),
            },
        )
        resp['HX-Trigger'] = json.dumps({'showToast': {'message': toast_msg, 'type': 'success'}})
        return resp

    return redirect('tracker:series_detail', slug=slug)


@login_required
def reading_history(request, slug):
    """Historique complet de lecture d'une série"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )

    entries = user_series.reading_entries.order_by('-read_at')
    paginator = Paginator(entries, 20)
    page = request.GET.get('page')
    entries_page = paginator.get_page(page)

    context = {
        'user_series': user_series,
        'entries': entries_page,
    }

    return render(request, 'tracker/reading_history.html', context)


@login_required
def delete_reading_entry(request, slug, entry_id):
    """Supprimer une entrée d'historique de lecture"""
    series = get_object_or_404(Series, slug=slug)
    user_series = get_object_or_404(
        UserSeries.objects.select_related('series'),
        series=series,
        user=request.user
    )
    entry = get_object_or_404(ReadingEntry, id=entry_id, user_series=user_series)

    if request.method == 'POST':
        chapter_number = entry.chapter_number
        entry.delete()
        messages.success(request, f"Chapitre {chapter_number} supprimé de l'historique !")
        return redirect('tracker:reading_history', slug=slug)

    return render(request, 'tracker/reading_entry_confirm_delete.html', {
        'user_series': user_series,
        'entry': entry
    })


@login_required
def reading_history_global(request):
    """Historique global de lecture de l'utilisateur"""
    user = request.user

    entries = ReadingEntry.objects.filter(
        user_series__user=user
    ).select_related('user_series__series').order_by('-read_at')

    paginator = Paginator(entries, 20)
    page = request.GET.get('page')
    entries_page = paginator.get_page(page)

    context = {
        'entries': entries_page,
    }
    return render(request, 'tracker/reading_history_global.html', context)

