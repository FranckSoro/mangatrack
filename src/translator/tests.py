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

    @patch('translator.library_sync.search_anilist_manga')
    @patch('translator.views.httpx.Client')
    def test_extract_auto_adds_missing_series_to_library_and_opens_reader(self, mock_client_cls, mock_anilist):
        mock_anilist.return_value = [
            {
                'anilist_id': 987654,
                'title': 'My Slain Dragon Bride',
                'alt_title': 'My Slain Dragon Bride',
                'series_type': 'manhwa',
                'author': 'Test Author',
                'total_chapters': 50,
                'cover_url': 'https://s4.anilist.co/file/anilistcdn/media/manga/cover/large/demo.jpg',
                'banner_url': 'https://s4.anilist.co/file/anilistcdn/media/manga/banner/demo.jpg',
                'synopsis': 'A fantasy romance synopsis.',
                'genres': ['Fantasy', 'Romance'],
            }
        ]
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'title': 'My Slain Dragon Bride - Chapter 25 - Asura Scans',
            'source_url': 'https://asuracomic.net/series/my-slain-dragon-bride-1a2b3c/chapter/25',
            'source_site': 'asuracomic.net',
            'referer': 'https://asuracomic.net/',
            'chapter_number': 25,
            'pages_count': 3,
            'pages': [{'index': 1, 'url': 'https://asuracomic.net/p1.webp'}],
        }
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp

        resp = self.client.post(
            reverse('translator:api_extract'),
            data=json.dumps({
                'url': 'https://asuracomic.net/series/my-slain-dragon-bride-1a2b3c/chapter/25',
                'source_lang': 'en',
                'target_lang': 'fr',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['auto_added_to_library'])
        self.assertTrue(payload['progress_updated'])
        self.assertEqual(payload['series_title'], 'My Slain Dragon Bride')
        self.assertIn('/translator/read/', payload['reader_url'])

        # Série ajoutée automatiquement + enrichie via AniList + Ch. 25 enregistré
        us = UserSeries.objects.get(user=self.user, series__anilist_id=987654)
        self.assertEqual(us.series.cover_external_url, 'https://s4.anilist.co/file/anilistcdn/media/manga/cover/large/demo.jpg')
        self.assertEqual(ReadingEntry.objects.filter(user_series=us, chapter_number=25).count(), 1)

        # Page lecteur dédiée accessible au propriétaire
        reader_resp = self.client.get(payload['reader_url'])
        self.assertEqual(reader_resp.status_code, 200)
        self.assertContains(reader_resp, 'My Slain Dragon Bride')
        self.assertContains(reader_resp, 'Chapitre 25')

        # Fiche série affiche le chapitre traduit cliquable vers le lecteur
        detail_resp = self.client.get(reverse('tracker:series_detail', args=[us.series.slug]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, payload['reader_url'])
        self.assertContains(detail_resp, 'Chapitres déjà ouverts dans le lecteur')

        # Autre utilisateur ne peut pas ouvrir ce chapitre privé (404)
        other = User.objects.create_user(username='other_reader', password='StrongPassword123!')
        self.client.force_login(other)
        self.assertEqual(self.client.get(payload['reader_url']).status_code, 404)

    @patch('translator.views.httpx.Client')
    def test_three_pass_chapter_endpoints_proxy_correctly(self, mock_client_cls):
        mock_client = mock_client_cls.return_value.__enter__.return_value

        # Pass 1: scan-page
        scan_resp = MagicMock()
        scan_resp.status_code = 200
        scan_resp.json.return_value = {
            'width': 800,
            'height': 1600,
            'bubbles_count': 1,
            'bubbles': [{'id': 0, 'original_text': 'SPEAK.'}],
        }
        mock_client.post.return_value = scan_resp
        r1 = self.client.post(
            reverse('translator:api_scan_page'),
            data=json.dumps({'image_url': 'https://example.com/p1.jpg', 'source_lang': 'en'}),
            content_type='application/json',
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()['bubbles_count'], 1)

        # Pass 2: translate-chapter (1 single request for the entire chapter)
        tr_resp = MagicMock()
        tr_resp.status_code = 200
        tr_resp.json.return_value = {
            'detected_lang': 'en',
            'target_lang': 'fr',
            'engine': 'groq',
            'translations': ['Parle.'],
        }
        mock_client.post.return_value = tr_resp
        r2 = self.client.post(
            reverse('translator:api_translate_chapter'),
            data=json.dumps({'texts': ['SPEAK.'], 'source_lang': 'auto', 'target_lang': 'fr'}),
            content_type='application/json',
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()['translations'], ['Parle.'])

        # Pass 3: render-page
        rnd_resp = MagicMock()
        rnd_resp.status_code = 200
        rnd_resp.json.return_value = {
            'width': 800,
            'height': 1600,
            'bubbles_count': 1,
            'rendered_on_image': True,
            'bubbles': [],
            'original_image': 'data:image/jpeg;base64,AAA',
            'translated_image': 'data:image/jpeg;base64,BBB',
        }
        mock_client.post.return_value = rnd_resp
        r3 = self.client.post(
            reverse('translator:api_render_page'),
            data=json.dumps({
                'image_url': 'https://example.com/p1.jpg',
                'target_lang': 'fr',
                'detected_lang': 'en',
                'bubbles': [{'id': 0, 'original_text': 'SPEAK.', 'translated_text': 'Parle.'}],
            }),
            content_type='application/json',
        )
        self.assertEqual(r3.status_code, 200)
        self.assertTrue(r3.json()['rendered_on_image'])

    def test_reader_escapes_script_breakout_in_cached_extract_json(self):
        from django.core.cache import cache

        malicious_title = "</script><script>window.__xss=1</script>"
        entry = TranslatedChapter.objects.create(
            user=self.user,
            series=self.series,
            source_mode='url',
            source_url='https://example.com/ch-99',
            source_site='example.com',
            title=malicious_title,
            chapter_number=99,
            source_lang='en',
            target_lang='fr',
            pages_count=1,
        )
        cache.set(
            f"mt_extract:{entry.id}",
            {
                'title': malicious_title,
                'pages': [{'index': 1, 'url': 'https://example.com/p1.jpg'}],
            },
            timeout=300,
        )
        resp = self.client.get(reverse('translator:reader', args=[entry.id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertNotIn('</script><script>window.__xss=1', html)
        self.assertIn('id="mt-initial-extract"', html)
        self.assertIn('\\u003C/script\\u003E', html)

    @override_settings(
        TRANSLATOR_API_SECRET='django-worker-shared-hmac-secret-2026',
        TRANSLATOR_PUBLIC_URL='https://worker.mangatrack.example',
    )
    @patch('translator.views.httpx.Client')
    def test_worker_hmac_token_never_exposes_raw_secret_and_signs_requests(self, mock_client_cls):
        entry = TranslatedChapter.objects.create(
            user=self.user,
            series=self.series,
            source_mode='url',
            source_url='https://example.com/ch-100',
            source_site='example.com',
            title='Solo Leveling Ch. 100',
            chapter_number=100,
            source_lang='en',
            target_lang='fr',
            pages_count=1,
        )
        resp = self.client.get(reverse('translator:reader', args=[entry.id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        # Raw secret must NEVER appear in rendered HTML
        self.assertNotIn('django-worker-shared-hmac-secret-2026', html)
        self.assertIn('translatorAuthToken', html)

        # Server-to-server proxy must attach X-Translator-Token header
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'bubbles_count': 0, 'bubbles': []}
        mock_client.post.return_value = mock_resp

        proxy_resp = self.client.post(
            reverse('translator:api_scan_page'),
            data=json.dumps({'image_url': 'https://example.com/p1.jpg'}),
            content_type='application/json',
        )
        self.assertEqual(proxy_resp.status_code, 200)
        sent_headers = mock_client.post.call_args.kwargs.get('headers', {})
        self.assertIn('X-Translator-Token', sent_headers)
        self.assertNotEqual(sent_headers['X-Translator-Token'], 'django-worker-shared-hmac-secret-2026')

    def test_translator_home_groups_chapters_by_series_and_supports_series_delete(self):
        for ch_num in range(21, 26):
            TranslatedChapter.objects.create(
                user=self.user,
                series=self.series,
                source_mode='url',
                source_url=f'https://asurascans.com/comics/solo-leveling/chapter/{ch_num}',
                source_site='asurascans.com',
                title=f'Solo Leveling Ch. {ch_num}',
                chapter_number=ch_num,
                source_lang='en',
                target_lang='fr',
                pages_count=18,
            )
        orphan = TranslatedChapter.objects.create(
            user=self.user,
            series=None,
            source_mode='upload',
            title='Planche locale test',
            source_lang='ja',
            target_lang='fr',
            pages_count=3,
        )

        resp = self.client.get(reverse('translator:home'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        # 5 chapters of Solo Leveling collapse into ONE single series card
        self.assertEqual(html.count(f'id="series-hist-card-{self.series.id}"'), 1)
        self.assertIn('5 ch.', html)
        self.assertIn('+ Ch. 26', html)
        self.assertIn('https://asurascans.com/comics/solo-leveling/chapter/26', html)
        self.assertIn('id="orphan-history-box"', html)

        # Fetch-based series history cleanup deletes only that series' translation history (not library or orphans)
        latest_entry = TranslatedChapter.objects.filter(user=self.user, series=self.series).first()
        del_resp = self.client.post(
            reverse('translator:delete_history', args=[latest_entry.id]),
            {'scope': 'series'},
            HTTP_X_REQUESTED_WITH='fetch',
        )
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()['deleted_count'], 5)
        self.assertEqual(TranslatedChapter.objects.filter(user=self.user, series=self.series).count(), 0)
        self.assertTrue(TranslatedChapter.objects.filter(id=orphan.id).exists())
        self.assertTrue(UserSeries.objects.filter(id=self.user_series.id).exists())

    def test_canonical_resolver_synonyms_chapter_filter_and_lossless_merge(self):
        from decimal import Decimal
        from tracker.catalog_resolver import resolve_series_metadata
        from translator.library_sync import repair_incomplete_series

        # 1. AniList synonym resolution ("Iron-Blooded Sword Hound" -> "Revenge of the Baskerville Bloodhound")
        # while penalizing a finished 12-chapter homonym when reading Ch. 190
        fake_anilist_results = [
            {
                'source': 'anilist',
                'anilist_id': 111,
                'title': 'Revenge of the Iron Sword',
                'all_titles': ['Revenge of the Iron Sword'],
                'series_type': 'manga',
                'author': 'Short Author',
                'total_chapters': 12,
                'anilist_status': 'FINISHED',
                'cover_url': 'https://cdn.example/short.jpg',
                'banner_url': '',
                'synopsis': 'Short manga.',
                'genres': ['Action'],
            },
            {
                'source': 'anilist',
                'anilist_id': 164980,
                'title': 'Revenge of the Baskerville Bloodhound',
                'alt_title': 'Cheolhyeolgeomga Sanyanggaeui Hoegwi',
                'all_titles': [
                    'Revenge of the Baskerville Bloodhound',
                    'Cheolhyeolgeomga Sanyanggaeui Hoegwi',
                    'Revenge of the Iron-Blooded Sword Hound',
                ],
                'series_type': 'manhwa',
                'author': 'Geombul, 레고밟았어',
                'total_chapters': None,
                'anilist_status': 'RELEASING',
                'cover_url': 'https://s4.anilist.co/cover/baskerville.jpg',
                'banner_url': 'https://s4.anilist.co/banner/baskerville.jpg',
                'synopsis': 'Vikir returns from the guillotine.',
                'genres': ['Action', 'Fantasy'],
            },
        ]
        resolved = resolve_series_metadata(
            'Revenge of the Iron-Blooded Sword Hound',
            chapter_number=Decimal('190'),
            anilist_search_fn=lambda q, per_page=8: fake_anilist_results,
        )
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved['anilist_id'], 164980)
        self.assertEqual(resolved['title'], 'Revenge of the Baskerville Bloodhound')

        # 2. Lossless repair & merge when an incomplete shell resolves to an anilist_id already in DB
        canonical = Series.objects.create(
            anilist_id=164980,
            title='Revenge of the Baskerville Bloodhound',
            series_type='manhwa',
            author='Geombul',
            cover_external_url='https://s4.anilist.co/cover/baskerville.jpg',
            created_by=self.user,
        )
        shell = Series.objects.create(
            title='Revenge of the Iron-Blooded Sword Hound',
            series_type='manhwa',
            author='',
            cover_external_url='',
            created_by=self.user,
        )
        shell_us = UserSeries.objects.create(
            user=self.user,
            series=shell,
            status='en_cours',
            is_favorite=True,
            source_url_template='https://asurascans.com/comics/revenge/chapter/{chapter}',
        )
        ReadingEntry.objects.create(user_series=shell_us, chapter_number=Decimal('190'))
        tc = TranslatedChapter.objects.create(
            user=self.user,
            series=shell,
            source_mode='url',
            source_url='https://asurascans.com/comics/revenge/chapter/190',
            title='Revenge Ch. 190',
            chapter_number=Decimal('190'),
            source_lang='en',
            target_lang='fr',
            pages_count=24,
        )

        with patch('translator.library_sync.search_anilist_manga', return_value=fake_anilist_results):
            merged_series, was_repaired = repair_incomplete_series(shell, force=True)

        self.assertTrue(was_repaired)
        self.assertEqual(merged_series.pk, canonical.pk)
        self.assertFalse(Series.objects.filter(pk=shell.pk).exists())
        tc.refresh_from_db()
        self.assertEqual(tc.series_id, canonical.pk)
        merged_us = UserSeries.objects.get(user=self.user, series=canonical)
        self.assertTrue(merged_us.is_favorite)
        self.assertEqual(merged_us.source_url_template, 'https://asurascans.com/comics/revenge/chapter/{chapter}')
        self.assertTrue(ReadingEntry.objects.filter(user_series=merged_us, chapter_number=Decimal('190')).exists())
