from __future__ import annotations
from datetime import timedelta
from decimal import Decimal
import uuid
from django.db import models
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils import timezone
from django.utils.text import slugify


def format_chapter_value(value) -> str:
    """Format Decimal/int chapter cleanly ('12.00' -> '12', '12.50' -> '12.5')."""
    if value is None:
        return "0"
    try:
        d = Decimal(str(value)).normalize()
        # Avoid scientific notation like '1E+2' for 100
        s = format(d, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s or "0"
    except Exception:
        return str(value)


class Genre(models.Model):
    """Genre de manga/manhwa/manhua"""
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(unique=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Series(models.Model):
    """Série partagée entre tous les utilisateurs"""
    SERIES_TYPE_CHOICES = [
        ('manga', 'Manga'),
        ('manhwa', 'Manhwa'),
        ('manhua', 'Manhua'),
        ('novel', 'Novel'),
    ]

    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=200, unique=True, blank=True)
    series_type = models.CharField(max_length=10, choices=SERIES_TYPE_CHOICES)
    author = models.CharField(max_length=200, blank=True, default='')
    cover = models.ImageField(upload_to='covers/', blank=True, null=True)
    cover_external_url = models.URLField(max_length=500, blank=True, default='')
    banner_url = models.URLField(max_length=500, blank=True, default='')
    synopsis = models.TextField(blank=True, default='')
    anilist_id = models.PositiveIntegerField(unique=True, null=True, blank=True)
    total_chapters = models.PositiveIntegerField(null=True, blank=True)
    genres = models.ManyToManyField(Genre, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_series')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['title']

    def __str__(self):
        return f"{self.title} ({self.get_series_type_display()})"

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.title) or f"series-{uuid.uuid4().hex[:8]}"
            slug = base_slug
            counter = 2
            while Series.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    @property
    def cover_url(self) -> str | None:
        if self.cover:
            return self.cover.url  # django-storages génère le presigned URL
        if self.cover_external_url:
            return self.cover_external_url
        return None


class UserSeries(models.Model):
    """Série dans la bibliothèque d'un utilisateur"""
    STATUS_CHOICES = [
        ('en_cours', 'En cours'),
        ('termine', 'Terminé'),
        ('pause', 'En pause'),
        ('abandonne', 'Abandonné'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='library')
    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name='user_series')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='en_cours')
    is_favorite = models.BooleanField(default=False)
    score = models.IntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)]
    )
    notes = models.TextField(blank=True, null=True)
    source_url_template = models.CharField(max_length=1000, blank=True, default='')
    last_source_url = models.URLField(max_length=1000, blank=True, default='')
    preferred_source_lang = models.CharField(max_length=10, default='auto')
    preferred_target_lang = models.CharField(max_length=10, default='fr')
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'series']
        indexes = [
            models.Index(fields=['user', 'status']),
            models.Index(fields=['user', 'is_favorite']),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.series.title}"

    def last_chapter_read(self) -> Decimal:
        """Dernier chapitre lu (réutilise l'annotation ORM `last_chapter` si présente pour éviter tout N+1)."""
        if hasattr(self, 'last_chapter'):
            return self.last_chapter if self.last_chapter is not None else Decimal('0')
        entry = self.reading_entries.order_by('-chapter_number').first()
        return entry.chapter_number if entry else Decimal('0')

    def next_chapter_number(self, current: Decimal | None = None) -> Decimal:
        """Calcule le prochain chapitre entier (ex. 0 -> 1, 24 -> 25, 24.5 -> 25)."""
        val = self.last_chapter_read() if current is None else Decimal(str(current or 0))
        return Decimal(int(val) + 1)

    def resolve_next_chapter_url(self, current: Decimal | None = None) -> str | None:
        """Construit l'URL du prochain chapitre à partir du modèle enregistré."""
        if not self.source_url_template or '{chapter}' not in self.source_url_template:
            return None
        nxt = format_chapter_value(self.next_chapter_number(current))
        return self.source_url_template.replace('{chapter}', nxt)

    def total_chapters_read(self):
        """Nombre total de chapitres lus (réutilise l'annotation `chapters_read_count` si disponible)."""
        if hasattr(self, 'chapters_read_count') and self.chapters_read_count is not None:
            return self.chapters_read_count
        return self.reading_entries.count()


class ReadingEntry(models.Model):
    """Entrée d'historique de lecture"""
    user_series = models.ForeignKey(
        UserSeries, on_delete=models.CASCADE, related_name='reading_entries'
    )
    chapter_number = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-read_at']
        indexes = [
            models.Index(fields=['user_series', '-chapter_number']),
        ]

    def __str__(self):
        return f"{self.user_series.series.title} - Chapitre {self.chapter_number}"


class ReadingSite(models.Model):
    """Site de lecture de manga/manhwa/manhua"""
    name = models.CharField(max_length=200, unique=True)
    url = models.URLField(max_length=500)
    logo = models.ImageField(upload_to='site_logos/', blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_sites')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Site de lecture'
        verbose_name_plural = 'Sites de lecture'

    def __str__(self):
        return self.name

    @property
    def logo_url(self) -> str | None:
        if not self.logo:
            return None
        return self.logo.url


class Notification(models.Model):
    """Notification pour l'utilisateur"""
    CATEGORY_CHOICES = [
        ('CHAPTER_UPDATE', 'Mise à jour de chapitre (FR)'),
        ('CHAPTER_EARLY_ACCESS', 'Chapitre en avance (Traduit)'),
        ('SYSTEM', 'Système'),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    target_url = models.URLField(max_length=500, blank=True, null=True)
    category = models.CharField(max_length=24, choices=CATEGORY_CHOICES, default='CHAPTER_UPDATE')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Notification pour {self.user.username} - {self.category}"


class NotificationPreference(models.Model):
    """Préférences de notification de l'utilisateur"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='notification_preferences')
    email_enabled = models.BooleanField(default=True)
    in_app_enabled = models.BooleanField(default=True)
    notify_fr_releases = models.BooleanField(default=True)
    notify_early_access_releases = models.BooleanField(default=True)

    def __str__(self):
        return f"Préférences de {self.user.username}"


class ScanSource(models.Model):
    """Source de scans connectée via le microservice (ex. AniVerse FR, Asura Scans EN)."""

    HEALTH_CHOICES = [
        ('ok', 'Opérationnelle'),
        ('degraded', 'Ralentie'),
        ('error', 'En erreur'),
    ]

    key = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=120)
    language = models.CharField(max_length=10, default='en')
    base_url = models.URLField(max_length=500)
    priority = models.PositiveSmallIntegerField(default=50)
    is_enabled = models.BooleanField(default=True)
    health_status = models.CharField(max_length=16, choices=HEALTH_CHOICES, default='ok')
    consecutive_errors = models.PositiveSmallIntegerField(default=0)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['priority', 'name']
        verbose_name = 'Source de scans'
        verbose_name_plural = 'Sources de scans'

    def __str__(self):
        return f"{self.name} ({self.language.upper()})"

    @property
    def is_french(self) -> bool:
        return (self.language or '').lower().startswith('fr')

    def mark_healthy(self) -> None:
        self.health_status = 'ok'
        self.consecutive_errors = 0
        self.last_error = ''
        self.last_checked_at = timezone.now()
        self.save(update_fields=['health_status', 'consecutive_errors', 'last_error', 'last_checked_at'])

    def mark_error(self, error_message: str) -> None:
        self.consecutive_errors = min(self.consecutive_errors + 1, 99)
        self.health_status = 'error' if self.consecutive_errors >= 3 else 'degraded'
        self.last_error = str(error_message or '')[:1000]
        self.last_checked_at = timezone.now()
        self.save(update_fields=['health_status', 'consecutive_errors', 'last_error', 'last_checked_at'])


class SeriesSourceLink(models.Model):
    """Pont partagé entre une Series canonique MangaTrack et sa fiche sur une source de scans."""

    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name='source_links')
    source = models.ForeignKey(ScanSource, on_delete=models.CASCADE, related_name='series_links')
    source_series_id = models.CharField(max_length=255)
    source_base_slug = models.CharField(max_length=255, blank=True, default='')
    source_url = models.URLField(max_length=1000)
    latest_chapter_number = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    latest_chapter_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    sync_error_count = models.PositiveSmallIntegerField(default=0)
    last_sync_error = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [
            ('source', 'source_series_id'),
            ('series', 'source'),
        ]
        indexes = [
            models.Index(fields=['source', '-latest_chapter_at']),
            models.Index(fields=['series', 'source']),
        ]
        verbose_name = 'Lien série-source'
        verbose_name_plural = 'Liens séries-sources'

    def __str__(self):
        return f"{self.series.title} @ {self.source.key} ({self.source_series_id})"


class ChapterRelease(models.Model):
    """Métadonnées légères d'un chapitre disponible sur une source (zéro image stockée)."""

    NEW_WINDOW_DAYS = 5

    source_link = models.ForeignKey(SeriesSourceLink, on_delete=models.CASCADE, related_name='chapters')
    chapter_number = models.DecimalField(max_digits=7, decimal_places=2)
    source_chapter_id = models.CharField(max_length=255, blank=True, default='')
    title = models.CharField(max_length=255, blank=True, default='')
    chapter_url = models.URLField(max_length=1000)
    preview_image_url = models.URLField(max_length=1000, blank=True, default='')
    published_at = models.DateTimeField(null=True, blank=True)
    discovered_at = models.DateTimeField(auto_now_add=True)
    is_locked = models.BooleanField(default=False)
    unlock_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [('source_link', 'chapter_number')]
        ordering = ['-chapter_number']
        indexes = [
            models.Index(fields=['source_link', '-chapter_number']),
            models.Index(fields=['-published_at']),
            models.Index(fields=['-discovered_at']),
        ]
        verbose_name = 'Chapitre disponible'
        verbose_name_plural = 'Chapitres disponibles'

    def __str__(self):
        return f"{self.source_link.series.title} Ch. {self.formatted_number} ({self.source_link.source.key})"

    @property
    def formatted_number(self) -> str:
        return format_chapter_value(self.chapter_number)

    @property
    def effective_date(self):
        return self.published_at or self.discovered_at

    @property
    def is_new(self) -> bool:
        dt = self.effective_date
        if not dt:
            return False
        return dt >= timezone.now() - timedelta(days=self.NEW_WINDOW_DAYS)

    @property
    def is_effectively_locked(self) -> bool:
        """Déverrouille automatiquement un chapitre dès que son timer `unlock_at` est expiré."""
        if not self.is_locked:
            return False
        if self.unlock_at and self.unlock_at <= timezone.now():
            return False
        return True


class TranslationUsageEvent(models.Model):
    """
    Journalisation légère des chapitres traduits par utilisateur (fondation silencieuse
    pour un futur suivi d'usage quotidien, sans aucun blocage actif).
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='translation_usage_events')
    series = models.ForeignKey(
        Series,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='translation_usage_events',
    )
    chapter_number = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    source_key = models.CharField(max_length=50, blank=True, default='')
    source_url = models.URLField(max_length=1000, blank=True, default='')
    usage_date = models.DateField(default=timezone.localdate)
    is_cache_hit = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'usage_date']),
        ]
        verbose_name = 'Usage de traduction'
        verbose_name_plural = 'Usages de traduction'

    def __str__(self):
        return f"{self.user.username} - {self.source_key or 'url'} ({self.usage_date})"
