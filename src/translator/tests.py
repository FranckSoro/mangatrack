import json
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from tracker.models import ReadingEntry, Series, UserSeries
from .models import TranslatedChapter


@override_settings(
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    }
)
class TranslatorAppTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='mangafan',
            email='mangafan@example.com',
            password='StrongPassword123!',
        )
        self.client.force_login(self.user)
        self.series = Series.objects.create(
            title='Solo Leveling',
            series_type='manhwa',
            author='Chugong',
            created_by=self.user,
        )
        self.user_series = UserSeries.objects.create(
            user=self.user,
            series=self.series,
            status='en_cours',
        )

    def test_translator_home_renders(self):
        resp = self.client.get(reverse('translator:home'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Traducteur de Chapitres')
        self.assertContains(resp, 'Solo Leveling')

    @patch('translator.views.httpx.Client')
    def test_extract_chapter_saves_metadata_history_only(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'title': 'Solo Leveling - Chapter 12',
            'source_url': 'https://example.com/solo-leveling/chapter-12',
            'source_site': 'example.com',
            'referer': 'https://example.com/',
            'chapter_number': 12,
            'pages_count': 2,
            'pages': [
                {'index': 1, 'url': 'https://example.com/p1.jpg'},
                {'index': 2, 'url': 'https://example.com/p2.jpg'},
            ],
        }
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp

        resp = self.client.post(
            reverse('translator:api_extract'),
            data=json.dumps({
                'url': 'https://example.com/solo-leveling/chapter-12',
                'source_lang': 'en',
                'target_lang': 'fr',
                'series_id': self.series.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload['pages_count'], 2)

        entry = TranslatedChapter.objects.get(id=payload['history_id'])
        self.assertEqual(entry.user, self.user)
        self.assertEqual(entry.series, self.series)
        self.assertEqual(entry.chapter_number, 12)
        self.assertEqual(entry.target_lang, 'fr')

    def test_mark_translated_chapter_as_read_creates_reading_entry(self):
        entry = TranslatedChapter.objects.create(
            user=self.user,
            series=self.series,
            source_url='https://example.com/ch-15',
            source_site='example.com',
            title='Solo Leveling Ch. 15',
            chapter_number=15,
            source_lang='ko',
            target_lang='fr',
            pages_count=20,
        )
        resp = self.client.post(
            reverse('translator:mark_as_read', args=[entry.id]),
            {'series_id': self.series.id, 'chapter_number': '15'},
        )
        self.assertEqual(resp.status_code, 200)
        entry.refresh_from_db()
        self.assertTrue(entry.marked_as_read)
        self.assertTrue(
            ReadingEntry.objects.filter(user_series=self.user_series, chapter_number=15).exists()
        )

    def test_delete_translated_chapter_history(self):
        entry = TranslatedChapter.objects.create(
            user=self.user,
            title='Old Chapter',
            source_lang='en',
            target_lang='fr',
        )
        resp = self.client.post(reverse('translator:delete_history', args=[entry.id]))
        self.assertRedirects(resp, reverse('translator:home'))
        self.assertFalse(TranslatedChapter.objects.filter(id=entry.id).exists())

    def test_translator_library_bridge_saves_url_template_and_resolves_next(self):
        from translator.views import derive_chapter_url_template

        # Numeric URLs derive clean templates; random UUID URLs (MangaDex) safely return ''
        self.assertEqual(
            derive_chapter_url_template('https://asurascans.com/comics/demo/chapter/25', 25),
            'https://asurascans.com/comics/demo/chapter/{chapter}',
        )
        self.assertEqual(
            derive_chapter_url_template('https://mangadex.org/chapter/12345678-1234-1234-1234-123456789abc', 25),
            '',
        )

        entry = TranslatedChapter.objects.create(
            user=self.user,
            series=self.series,
            source_url='https://asurascans.com/comics/solo-leveling/chapter/25',
            source_site='asurascans.com',
            title='Solo Leveling Ch. 25',
            chapter_number=25,
            source_lang='en',
            target_lang='fr',
            pages_count=18,
        )
        resp = self.client.post(
            reverse('translator:mark_as_read', args=[entry.id]),
            {'series_id': self.series.id, 'chapter_number': '25.5'},
        )
        self.assertEqual(resp.status_code, 200)
        self.user_series.refresh_from_db()
        # Because 25.5 didn't match /25 in URL, test exact numeric sync too
        entry2 = TranslatedChapter.objects.create(
            user=self.user,
            series=self.series,
            source_url='https://asurascans.com/comics/solo-leveling/chapter/26',
            source_site='asurascans.com',
            title='Solo Leveling Ch. 26',
            chapter_number=26,
            source_lang='en',
            target_lang='fr',
            pages_count=18,
        )
        self.client.post(
            reverse('translator:mark_as_read', args=[entry2.id]),
            {'series_id': self.series.id, 'chapter_number': '26'},
        )
        self.user_series.refresh_from_db()
        self.assertEqual(
            self.user_series.source_url_template,
            'https://asurascans.com/comics/solo-leveling/chapter/{chapter}',
        )
        self.assertEqual(
            self.user_series.resolve_next_chapter_url(),
            'https://asurascans.com/comics/solo-leveling/chapter/27',
        )
