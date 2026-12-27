from django import template
from tracker.models import format_chapter_value

register = template.Library()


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
