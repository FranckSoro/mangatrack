from django.contrib.auth.models import User
from django.db import models

from tracker.models import Series


class TranslatedChapter(models.Model):
    """
    Historique léger des chapitres traduits par l'utilisateur.
    Aucune image ou planche n'est jamais stockée en base de données ni sur S3.
    """

    SOURCE_MODE_CHOICES = [
        ('url', 'Lien externe (URL)'),
        ('upload', 'Planches temporaires'),
    ]

    SOURCE_LANG_CHOICES = [
        ('auto', 'Détection automatique'),
        ('en', 'Anglais'),
        ('ko', 'Coréen'),
        ('ja', 'Japonais'),
        ('zh-CN', 'Chinois'),
        ('es', 'Espagnol'),
        ('fr', 'Français'),
    ]

    TARGET_LANG_CHOICES = [
        ('fr', 'Français'),
        ('en', 'Anglais'),
        ('es', 'Espagnol'),
        ('de', 'Allemand'),
        ('it', 'Italien'),
        ('pt', 'Portugais'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='translated_chapters',
    )
    series = models.ForeignKey(
        Series,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='translated_chapters',
    )
    source_mode = models.CharField(
        max_length=10,
        choices=SOURCE_MODE_CHOICES,
        default='url',
    )
    source_url = models.URLField(max_length=1000, blank=True, default='')
    source_site = models.CharField(max_length=255, blank=True, default='')
    title = models.CharField(max_length=255)
    chapter_number = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    source_lang = models.CharField(max_length=10, choices=SOURCE_LANG_CHOICES, default='auto')
    target_lang = models.CharField(max_length=10, choices=TARGET_LANG_CHOICES, default='fr')
    pages_count = models.PositiveIntegerField(default=0)
    marked_as_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_opened_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_opened_at']
        indexes = [
            models.Index(fields=['user', '-last_opened_at']),
        ]
        verbose_name = 'Chapitre traduit'
        verbose_name_plural = 'Chapitres traduits'

    def __str__(self):
        return f"{self.title} ({self.source_lang} -> {self.target_lang})"
