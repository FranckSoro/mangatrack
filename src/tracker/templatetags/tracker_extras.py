from __future__ import annotations

from datetime import datetime, timedelta
from django import template
from django.utils import timezone

from tracker.models import ChapterRelease, format_chapter_value

register = template.Library()

_FR_MONTHS_SHORT = (
    '', 'janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin',
    'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.',
)


def _coerce_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return timezone.make_aware(value) if timezone.is_naive(value) else value
    if isinstance(value, str):
        raw = value.strip()
        if not raw or raw.startswith('0001-01-01'):
            return None
        try:
            dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            return timezone.make_aware(dt) if timezone.is_naive(dt) else dt
        except ValueError:
            return None
    return None


@register.simple_tag
def url_replace(request, field, value):
    """Remplace un paramètre d'URL sans dupliquer les autres."""
    dict_ = request.GET.copy()
    dict_[field] = value
    return dict_.urlencode()


@register.filter
def format_chapter(value):
    """Affiche proprement un numéro de chapitre (12.00 -> '12', 12.50 -> '12.5')."""
    return format_chapter_value(value)


@register.filter
def dict_get(mapping, key):
    if isinstance(mapping, dict):
        return mapping.get(key)
    return None


@register.filter
def is_chapter_new(value) -> bool:
    """Retourne True si la date d'apparition est strictement inférieure à 5 jours."""
    dt = _coerce_datetime(value)
    if dt is None:
        return False
    return dt >= timezone.now() - timedelta(days=ChapterRelease.NEW_WINDOW_DAYS)


@register.filter
def chapter_date_label(value) -> str:
    """
    Règle MangaTrack :
    - Moins de 5 jours -> 'Nouveau'
    - 5 jours et plus  -> date courte en français (ex. '18 déc.' ou '18 déc. 2025')
    """
    dt = _coerce_datetime(value)
    if dt is None:
        return ''
    now = timezone.now()
    if dt >= now - timedelta(days=ChapterRelease.NEW_WINDOW_DAYS):
        return 'Nouveau'
    local_dt = timezone.localtime(dt)
    month_label = _FR_MONTHS_SHORT[local_dt.month]
    if local_dt.year == timezone.localtime(now).year:
        return f"{local_dt.day} {month_label}"
    return f"{local_dt.day} {month_label} {local_dt.year}"
