from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .admin import ReadingSiteAdmin
from .models import Notification, NotificationPreference, ReadingSite, Series, UserSeries


@override_settings(
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    }
)
class BugFixesRegressionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='reader1',
            email='reader1@example.com',
            password='StrongPassword123!',
        )
        self.other_user = User.objects.create_user(
            username='reader2',
            email='reader2@example.com',
            password='StrongPassword123!',
        )
        self.client.force_login(self.user)

    def test_series_unique_slug_and_non_latin_title(self):
        s1 = Series.objects.create(
            title='Solo Leveling',
            series_type='manhwa',
            author='Chugong',
            created_by=self.user,
        )
        s2 = Series.objects.create(
            title='Solo Leveling',
            series_type='manhwa',
            author='Chugong',
            created_by=self.other_user,
        )
        s3 = Series.objects.create(
            title='ワンピース',
            series_type='manga',
            author='Oda',
            created_by=self.user,
        )
        self.assertEqual(s1.slug, 'solo-leveling')
        self.assertEqual(s2.slug, 'solo-leveling-2')
        self.assertTrue(s3.slug.startswith('series-'))

    def test_edit_profile_loads_and_saves_notification_preferences(self):
        response = self.client.get(reverse('tracker:edit_profile'))
        self.assertEqual(response.status_code, 200)

        post_response = self.client.post(
            reverse('tracker:edit_profile'),
            {
                'username': 'reader1',
                'email': 'new@example.com',
                'in_app_enabled': 'on',
            },
        )
        self.assertRedirects(post_response, reverse('tracker:profile'))
        pref = NotificationPreference.objects.get(user=self.user)
        self.assertTrue(pref.in_app_enabled)
        self.assertFalse(pref.email_enabled)

    def test_notifications_list_and_htmx_mark_read(self):
        notif = Notification.objects.create(
            user=self.user,
            message='Nouveau chapitre disponible !',
            target_url='/library/solo-leveling/',
        )

        list_response = self.client.get(reverse('tracker:notifications_list'))
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, 'Tout marquer comme lu')

        htmx_list_response = self.client.post(
            reverse('tracker:mark_notification_read', args=[notif.id]),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(htmx_list_response.status_code, 200)
        self.assertContains(htmx_list_response, 'hx-swap-oob="outerHTML"')
        notif.refresh_from_db()
        self.assertTrue(notif.is_read)

        notif2 = Notification.objects.create(
            user=self.user,
            message='Chapitre 2',
        )
        htmx_dropdown_response = self.client.post(
            reverse('tracker:mark_notification_read', args=[notif2.id]) + '?source=dropdown',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(htmx_dropdown_response.status_code, 200)
        self.assertContains(htmx_dropdown_response, 'dropdown-content')
        self.assertContains(htmx_dropdown_response, 'hx-swap-oob="outerHTML"')

    def test_library_renders_abandoned_badge_cleanly(self):
        series = Series.objects.create(
            title='Abandoned Manga',
            series_type='manga',
            author='Author',
            created_by=self.user,
        )
        UserSeries.objects.create(user=self.user, series=series, status='abandonne')

        response = self.client.get(reverse('tracker:library'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'text-rose-400')
        self.assertContains(response, 'Abandonné')
        self.assertNotContains(response, 'else %}')

    def test_edit_series_blocked_for_non_creator(self):
        series = Series.objects.create(
            title='Shared Manga',
            series_type='manga',
            author='Author',
            created_by=self.other_user,
        )
        UserSeries.objects.create(user=self.user, series=series, status='en_cours')

        response = self.client.get(reverse('tracker:edit_series', args=[series.slug]))
        self.assertRedirects(response, reverse('tracker:series_detail', args=[series.slug]))

    def test_reading_site_admin_logo_preview_property(self):
        site = ReadingSite(
            name='MangaDex',
            url='https://mangadex.org',
            created_by=self.user,
        )
        site_admin = ReadingSiteAdmin(ReadingSite, AdminSite())
        self.assertEqual(site_admin.logo_preview(site), 'Aucun logo')
        site.logo.name = 'site_logos/test.png'
        # Overriding url check via mockable property access shouldn't raise TypeError
        preview = site_admin.logo_preview(site)
        self.assertIn('<img src=', preview)

    def test_anilist_1click_import_and_deduplication(self):
        from unittest.mock import patch

        fake_media = {
            'anilist_id': 105398,
            'title': 'Solo Leveling',
            'alt_title': 'Na Honjaman Level Up',
            'series_type': 'manhwa',
            'series_type_label': 'Manhwa',
            'author': 'Chugong, DUBU',
            'total_chapters': 201,
            'cover_url': 'https://s4.anilist.co/file/anilistcdn/media/manga/cover/large/bx105398.jpg',
            'banner_url': 'https://s4.anilist.co/file/anilistcdn/media/manga/banner/105398.jpg',
            'synopsis': 'Sung Jin-Woo rises from E-rank hunter.',
            'genres': ['Action', 'Fantasy'],
            'anilist_status': 'FINISHED',
        }
        with patch('tracker.views.fetch_anilist_media', return_value=fake_media):
            resp1 = self.client.post(
                reverse('tracker:import_catalog_series'),
                {'anilist_id': '105398'},
                HTTP_HX_REQUEST='true',
            )
            self.assertEqual(resp1.status_code, 200)
            self.assertContains(resp1, 'Ajoutée')

            # Second import by another user reuses the same shared Series (zero duplicates!)
            self.client.force_login(self.other_user)
            resp2 = self.client.post(
                reverse('tracker:import_catalog_series'),
                {'anilist_id': '105398'},
                HTTP_HX_REQUEST='true',
            )
            self.assertEqual(resp2.status_code, 200)

        self.assertEqual(Series.objects.filter(anilist_id=105398).count(), 1)
        s = Series.objects.get(anilist_id=105398)
        self.assertEqual(s.cover_url, fake_media['cover_url'])
        self.assertEqual(s.genres.count(), 2)

    def test_quick_chapter_increment_decimals_and_autocomplete(self):
        from decimal import Decimal
        from tracker.models import ReadingEntry, format_chapter_value

        series = Series.objects.create(
            title='Short Manhwa',
            series_type='manhwa',
            author='Author',
            total_chapters=13,
            created_by=self.user,
        )
        us = UserSeries.objects.create(user=self.user, series=series, status='en_cours')

        # Log decimal chapter 12.5
        resp_dec = self.client.post(
            reverse('tracker:add_chapter', args=[series.slug]),
            {'chapter_number': '12.5'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_dec.status_code, 200)
        self.assertEqual(format_chapter_value(us.last_chapter_read()), '12.5')

        # Quick +1 from 12.5 -> 13 -> hits total_chapters=13 -> auto-completes to 'termine'!
        resp_inc = self.client.post(
            reverse('tracker:quick_chapter', args=[series.slug]) + '?target=card',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_inc.status_code, 200)
        us.refresh_from_db()
        self.assertEqual(us.last_chapter_read(), Decimal('13'))
        self.assertEqual(us.status, 'termine')
        self.assertEqual(ReadingEntry.objects.filter(user_series=us).count(), 2)

    def test_quick_meta_inline_status_and_score(self):
        series = Series.objects.create(
            title='Inline Meta Series',
            series_type='manga',
            author='Author',
            created_by=self.user,
        )
        us = UserSeries.objects.create(user=self.user, series=series, status='en_cours')

        resp_status = self.client.post(
            reverse('tracker:quick_meta', args=[series.slug]),
            {'status': 'pause'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_status.status_code, 200)
        us.refresh_from_db()
        self.assertEqual(us.status, 'pause')

        resp_score = self.client.post(
            reverse('tracker:quick_meta', args=[series.slug]),
            {'score': '9'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_score.status_code, 200)
        us.refresh_from_db()
        self.assertEqual(us.score, 9)
