from django.contrib import admin

from .models import TranslatedChapter


@admin.register(TranslatedChapter)
class TranslatedChapterAdmin(admin.ModelAdmin):
    list_display = [
        'title',
        'user',
        'source_site',
        'source_lang',
        'target_lang',
        'pages_count',
        'marked_as_read',
        'last_opened_at',
    ]
    list_filter = ['source_mode', 'source_lang', 'target_lang', 'marked_as_read', 'created_at']
    search_fields = ['title', 'source_url', 'source_site', 'user__username']
    raw_id_fields = ['user', 'series']
    readonly_fields = ['created_at', 'last_opened_at']
    ordering = ['-last_opened_at']
