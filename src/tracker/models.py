from __future__ import annotations
from decimal import Decimal
import uuid
from django.db import models
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator, MaxValueValidator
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
        ('CHAPTER_UPDATE', 'Mise à jour de chapitre'),
        ('SYSTEM', 'Système'),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    target_url = models.URLField(max_length=500, blank=True, null=True)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='CHAPTER_UPDATE')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Notification pour {self.user.username} - {self.category}"


class NotificationPreference(models.Model):
    """Préférences de notification de l'utilisateur"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='notification_preferences')
    email_enabled = models.BooleanField(default=True)
    in_app_enabled = models.BooleanField(default=True)

    def __str__(self):
        return f"Préférences de {self.user.username}"
