from django import template
from django.utils.timesince import timesince
from django.utils.translation import gettext as _

register = template.Library()

@register.filter(name='timesdelta')
def timesdelta(value):
    """Affiche le temps écoulé de manière concise"""
    if not value:
        return ""
    return timesince(value)
