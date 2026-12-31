from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from tracker.models import (
    ChapterRelease,
    Notification,
    NotificationPreference,
    ReadingEntry,
    ScanSource,
    Series,
    SeriesSourceLink,
    TranslationUsageEvent,
    UserSeries,
)
from tracker.templatetags.tracker_extras import chapter_date_label, is_chapter_new
from tracker.source_sync import (
    auto_match_aniverse_for_series,
    link_series_to_source,
    sync_from_latest_feed,
    upsert_chapters_for_link,
)
from tracker.unified_chapters import (
    TIER_EARLY_ACCESS,
    TIER_EXCLUSIVE_TRANSLATED,
    TIER_FR_DIRECT,
    build_unified_overviews_for_series_ids,
)


@override_settings(
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    }
)
class UnifiedChaptersAndSourceSyncTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(username='alice', password='pw')
        self.user_b = User.objects.create_user(username='bob', password='pw')
        self.user_c = User.objects.create_user(username='carol', password='pw')
        self.user_d = User.objects.create_user(username='dave', password='pw')

        self.aniverse = ScanSource.objects.get(key='aniverse')
        self.asura = ScanSource.objects.get(key='asurascans')

        self.series = Series.objects.create(
            title='Solo Leveling: Ragnarok',
            series_type='manhwa',
            anilist_id=179445,
            created_by=self.user_a,
        )

    def test_default_sources_seeded_by_migration(self):
        self.assertEqual(self.aniverse.language, 'fr')
        self.assertEqual(self.asura.language, 'en')
        self.assertLess(self.aniverse.priority, self.asura.priority)

    def test_unified_list_tiers_five_day_new_rule_and_fr_to_translated_bridge(self):
        now = timezone.now()
        link_fr = link_series_to_source(
            self.series,
            self.aniverse,
            source_series_id='solo-leveling-ragnarok',
            source_url='https://aniverse.fr/manga/solo-leveling-ragnarok',
        )
        link_en = link_series_to_source(
            self.series,
            self.asura,
            source_series_id='solo-leveling-ragnarok',
            source_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8',
        )

        # FR chapters up to 80 (79 is 8 days old -> not new; 80 is 3 days old -> new)
        ChapterRelease.objects.create(
            source_link=link_fr,
            chapter_number=Decimal('79'),
            chapter_url='https://aniverse.fr/read/solo-leveling-ragnarok/ch79',
            published_at=now - timedelta(days=8),
        )
        ChapterRelease.objects.create(
            source_link=link_fr,
            chapter_number=Decimal('80'),
            chapter_url='https://aniverse.fr/read/solo-leveling-ragnarok/ch80',
            published_at=now - timedelta(days=3),
        )
        # EN overlaps 80 and goes ahead with 80.5, 81, plus a locked 82
        ChapterRelease.objects.create(
            source_link=link_en,
            chapter_number=Decimal('80'),
            chapter_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8/chapter/80',
            published_at=now - timedelta(days=6),
        )
        ChapterRelease.objects.create(
            source_link=link_en,
            chapter_number=Decimal('80.5'),
            chapter_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8/chapter/80.5',
            published_at=now - timedelta(days=2),
        )
        ChapterRelease.objects.create(
            source_link=link_en,
            chapter_number=Decimal('81'),
            chapter_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8/chapter/81',
            published_at=now - timedelta(hours=6),
        )
        ChapterRelease.objects.create(
            source_link=link_en,
            chapter_number=Decimal('82'),
            chapter_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8/chapter/82',
            published_at=now - timedelta(hours=1),
            is_locked=True,
        )

        # Single SQL query batch build
        with self.assertNumQueries(1):
            overviews = build_unified_overviews_for_series_ids(
                [self.series.id],
                last_read_by_series={self.series.id: Decimal('79')},
                now=now,
            )

        ov = overviews[self.series.id]
        self.assertTrue(ov.has_fr_source)
        self.assertTrue(ov.has_non_fr_source)
        self.assertEqual(ov.latest_fr_chapter, Decimal('80'))
        self.assertEqual(ov.latest_overall_chapter, Decimal('81'))  # skips locked 82
        self.assertEqual([c.formatted_number for c in ov.latest_two], ['81', '80.5'])
        self.assertEqual(ov.unread_fr_count, 1)  # Ch. 80
        self.assertEqual(ov.unread_early_count, 2)  # Ch. 80.5 & 81

        ch79 = ov.get_chapter(Decimal('79'))
        ch80 = ov.get_chapter(Decimal('80'))
        ch80_5 = ov.get_chapter(Decimal('80.5'))
        ch81 = ov.get_chapter(Decimal('81'))

        self.assertEqual(ch79.tier, TIER_FR_DIRECT)
        self.assertFalse(ch79.is_new)  # 8 days >= 5 days
        self.assertTrue(ch79.is_read)

        self.assertEqual(ch80.tier, TIER_FR_DIRECT)
        self.assertEqual(ch80.primary_release.source_link, link_fr)
        self.assertEqual(len(ch80.alternate_releases), 1)
        self.assertTrue(ch80.is_new)  # 3 days < 5 days
        self.assertFalse(ch80.is_read)

        self.assertEqual(ch80_5.tier, TIER_EARLY_ACCESS)
        self.assertEqual(ch80_5.badge_label, 'Traduit en avance')
        self.assertEqual(ch81.tier, TIER_EARLY_ACCESS)

        # Bridge detection at the exact FR -> Early Access boundary
        prev_c, next_c = ov.get_neighbors(Decimal('80'))
        self.assertEqual(prev_c.chapter_number, Decimal('79'))
        self.assertEqual(next_c.chapter_number, Decimal('80.5'))
        self.assertTrue(ov.is_fr_to_translated_bridge(ch80, next_c))
        self.assertFalse(ov.is_fr_to_translated_bridge(ch79, ch80))
        self.assertFalse(ov.is_fr_to_translated_bridge(ch80_5, ch81))

    def test_en_only_series_classified_as_exclusive_translated(self):
        en_only = Series.objects.create(title='Exclusive Manhwa', series_type='manhwa', created_by=self.user_a)
        link_en = link_series_to_source(
            en_only,
            self.asura,
            source_series_id='exclusive-manhwa',
            source_url='https://asurascans.com/comics/exclusive-manhwa-a1b2c3d4',
        )
        ChapterRelease.objects.create(
            source_link=link_en,
            chapter_number=Decimal('12'),
            chapter_url='https://asurascans.com/comics/exclusive-manhwa-a1b2c3d4/chapter/12',
        )
        ov = build_unified_overviews_for_series_ids([en_only.id])[en_only.id]
        self.assertTrue(ov.is_exclusive_translated)
        self.assertEqual(ov.chapters[0].tier, TIER_EXCLUSIVE_TRANSLATED)
        self.assertEqual(ov.chapters[0].badge_label, 'Traduit')

    def test_incremental_sync_notifications_respect_preferences_and_deduplicate_read_ahead(self):
        # User A: en_cours, read up to 80, wants both FR & Early Access
        us_a = UserSeries.objects.create(user=self.user_a, series=self.series, status='en_cours')
        ReadingEntry.objects.create(user_series=us_a, chapter_number=Decimal('80'))
        NotificationPreference.objects.create(
            user=self.user_a, in_app_enabled=True, notify_fr_releases=True, notify_early_access_releases=True
        )

        # User B: en_cours, already read up to 82 in advance -> should NOT be notified when FR ch. 81 arrives!
        us_b = UserSeries.objects.create(user=self.user_b, series=self.series, status='en_cours')
        ReadingEntry.objects.create(user_series=us_b, chapter_number=Decimal('82'))
        NotificationPreference.objects.create(
            user=self.user_b, in_app_enabled=True, notify_fr_releases=True, notify_early_access_releases=True
        )

        # User C: termine -> should NOT be notified
        UserSeries.objects.create(user=self.user_c, series=self.series, status='termine')

        # User D: en_cours, read up to 80, disabled early access notifications
        us_d = UserSeries.objects.create(user=self.user_d, series=self.series, status='en_cours')
        ReadingEntry.objects.create(user_series=us_d, chapter_number=Decimal('80'))
        NotificationPreference.objects.create(
            user=self.user_d, in_app_enabled=True, notify_fr_releases=True, notify_early_access_releases=False
        )

        link_fr = link_series_to_source(
            self.series,
            self.aniverse,
            source_series_id='solo-leveling-ragnarok',
            source_url='https://aniverse.fr/manga/solo-leveling-ragnarok',
        )
        link_en = link_series_to_source(
            self.series,
            self.asura,
            source_series_id='solo-leveling-ragnarok',
            source_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8',
        )

        # Initial seed must NOT spam notifications
        added, _, sent = upsert_chapters_for_link(
            link_fr,
            [{'chapter_number': '80', 'chapter_url': 'https://aniverse.fr/read/slr/80'}],
        )
        self.assertEqual(added, 1)
        self.assertEqual(sent, 0)

        upsert_chapters_for_link(
            link_en,
            [{'chapter_number': '82', 'chapter_url': 'https://asurascans.com/comics/slr/chapter/82'}],
        )
        self.assertEqual(Notification.objects.count(), 0)

        # New FR chapter 81 arrives: User A & User D notified; User B deduplicated (already at 82); User C skipped
        added, _, sent = upsert_chapters_for_link(
            link_fr,
            [
                {'chapter_number': '80', 'chapter_url': 'https://aniverse.fr/read/slr/80'},
                {'chapter_number': '81', 'chapter_url': 'https://aniverse.fr/read/slr/81'},
            ],
        )
        self.assertEqual(added, 1)
        self.assertEqual(sent, 2)
        notified_users = set(Notification.objects.filter(category='CHAPTER_UPDATE').values_list('user_id', flat=True))
        self.assertEqual(notified_users, {self.user_a.id, self.user_d.id})

        # New EN chapter 83 arrives on Asura (plus locked 84): User A & User B notified; User D opted out of early access
        added_en, _, sent_en = upsert_chapters_for_link(
            link_en,
            [
                {'chapter_number': '83', 'chapter_url': 'https://asurascans.com/comics/slr/chapter/83'},
                {'chapter_number': '84', 'chapter_url': 'https://asurascans.com/comics/slr/chapter/84', 'is_locked': True},
            ],
        )
        self.assertEqual(added_en, 2)
        self.assertEqual(sent_en, 2)
        early_users = set(
            Notification.objects.filter(category='CHAPTER_EARLY_ACCESS').values_list('user_id', flat=True)
        )
        self.assertEqual(early_users, {self.user_a.id, self.user_b.id})

    @patch('tracker.source_sync.resolve_known_anilist')
    def test_auto_match_aniverse_and_passive_latest_feed_sync(self, mock_known):
        mock_known.return_value = {
            179445: {
                'anilist_id': 179445,
                'slug': 'solo-leveling-ragnarok',
                'title': 'Solo Leveling: Ragnarok',
                'series_url': 'https://aniverse.fr/manga/solo-leveling-ragnarok',
            }
        }
        linked = auto_match_aniverse_for_series([self.series])
        self.assertEqual(linked, 1)
        link = SeriesSourceLink.objects.get(series=self.series, source=self.aniverse)
        self.assertEqual(link.source_series_id, 'solo-leveling-ragnarok')

        # Passive feed sync updates chapters cleanly
        fake_feed = [
            {
                'source_series_id': 'solo-leveling-ragnarok',
                'base_slug': 'solo-leveling-ragnarok',
                'anilist_id': 179445,
                'series_url': 'https://aniverse.fr/manga/solo-leveling-ragnarok',
                'latest_chapters': [
                    {
                        'chapter_number': '55',
                        'chapter_url': 'https://aniverse.fr/read/solo-leveling-ragnarok/ch55',
                        'published_at': '2026-12-30T10:00:00Z',
                    }
                ],
            }
        ]
        with patch('tracker.source_sync.fetch_source_latest', return_value=fake_feed):
            rep = sync_from_latest_feed('aniverse', pages=1)
        self.assertEqual(rep.links_checked, 1)
        self.assertEqual(rep.chapters_added, 1)
        link.refresh_from_db()
        self.assertEqual(link.latest_chapter_number, Decimal('55.00'))

        # CLI command runs cleanly with mocked feed
        with patch('tracker.source_sync.fetch_source_latest', return_value=fake_feed):
            call_command('sync_sources', '--latest-only', '--source', 'aniverse')

    def test_silent_translation_usage_event_scoped_to_user(self):
        TranslationUsageEvent.objects.create(
            user=self.user_a,
            series=self.series,
            chapter_number=Decimal('81'),
            source_key='asurascans',
        )
        self.assertEqual(TranslationUsageEvent.objects.filter(user=self.user_a).count(), 1)
        self.assertEqual(TranslationUsageEvent.objects.filter(user=self.user_b).count(), 0)

    def test_chapter_date_label_five_day_rule(self):
        now = timezone.now()
        self.assertTrue(is_chapter_new(now - timedelta(days=2)))
        self.assertEqual(chapter_date_label(now - timedelta(days=2)), 'Nouveau')
        old_dt = now - timedelta(days=7)
        self.assertFalse(is_chapter_new(old_dt))
        self.assertNotEqual(chapter_date_label(old_dt), 'Nouveau')
        self.assertTrue(len(chapter_date_label(old_dt)) >= 5)

    def test_hybrid_reader_direct_fr_bridge_and_translated_usage_logging(self):
        self.client.force_login(self.user_a)
        UserSeries.objects.create(user=self.user_a, series=self.series, status='en_cours')

        link_fr = link_series_to_source(
            self.series,
            self.aniverse,
            source_series_id='solo-leveling-ragnarok',
            source_url='https://aniverse.fr/manga/solo-leveling-ragnarok',
        )
        link_en = link_series_to_source(
            self.series,
            self.asura,
            source_series_id='solo-leveling-ragnarok',
            source_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8',
        )
        rel_fr = ChapterRelease.objects.create(
            source_link=link_fr,
            chapter_number=Decimal('80'),
            chapter_url='https://aniverse.fr/read/solo-leveling-ragnarok/ch80',
            published_at=timezone.now() - timedelta(days=2),
        )
        rel_en = ChapterRelease.objects.create(
            source_link=link_en,
            chapter_number=Decimal('81'),
            chapter_url='https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8/chapter/81',
            published_at=timezone.now() - timedelta(hours=3),
        )

        # 1. Opening last FR chapter via readable slug URL enters direct mode & renders FR -> Translated bridge modal
        url_fr = reverse('read_chapter_slug', kwargs={'series_slug': self.series.slug, 'chapter_num': '80'})
        self.assertEqual(url_fr, f'/read/{self.series.slug}/chapitre-80/')
        resp_fr = self.client.get(url_fr)
        self.assertEqual(resp_fr.status_code, 200)
        self.assertContains(resp_fr, '"readMode": "direct"')
        self.assertContains(resp_fr, '"isBridge": true')
        self.assertContains(resp_fr, 'Fin des chapitres VF disponibles')
        self.assertNotContains(resp_fr, 'Asura Scans')
        self.assertEqual(TranslationUsageEvent.objects.filter(user=self.user_a).count(), 0)

        # Legacy release_id route redirects cleanly to readable slug URL
        resp_legacy = self.client.get(reverse('translator:read_release', kwargs={'release_id': rel_fr.id}))
        self.assertEqual(resp_legacy.status_code, 302)
        self.assertEqual(resp_legacy['Location'], url_fr)

        # 2. Opening Early Access EN chapter enters translated mode & logs 1 silent usage event (deduplicated on F5)
        url_en = reverse('read_chapter_slug', kwargs={'series_slug': self.series.slug, 'chapter_num': '81'})
        resp_en = self.client.get(url_en)
        self.assertEqual(resp_en.status_code, 200)
        self.assertContains(resp_en, '"readMode": "translated"')
        self.assertEqual(TranslationUsageEvent.objects.filter(user=self.user_a).count(), 1)
        self.client.get(url_en)
        self.assertEqual(TranslationUsageEvent.objects.filter(user=self.user_a).count(), 1)

        # 3. Dashboard, Library (including ?updates=on), and Series Detail render cleanly with latest 2 chapters
        resp_dash = self.client.get(reverse('tracker:dashboard'))
        self.assertEqual(resp_dash.status_code, 200)
        self.assertContains(resp_dash, 'Nouveau')

        resp_lib = self.client.get(reverse('tracker:library'))
        self.assertEqual(resp_lib.status_code, 200)
        self.assertContains(resp_lib, 'Ch. 81')
        self.assertContains(resp_lib, 'Ch. 80')
        self.assertContains(resp_lib, 'Nouveau')

        resp_detail = self.client.get(reverse('tracker:series_detail', kwargs={'slug': self.series.slug}))
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, 'Traduit en avance')
        self.assertContains(resp_detail, 'VF')
        self.assertNotContains(resp_detail, 'AniVerse')
        self.assertNotContains(resp_detail, 'Asura Scans')

    def test_explore_view_and_one_click_follow_and_read(self):
        self.client.force_login(self.user_a)
        fake_ani = [
            {
                'source_key': 'aniverse',
                'source_series_id': 'blue-lock',
                'base_slug': 'blue-lock',
                'title': 'Blue Lock',
                'series_url': 'https://aniverse.fr/manga/blue-lock',
                'cover_url': 'https://cdn.onefy.me/poster.jpg',
                'series_type': 'manga',
                'anilist_id': 106130,
                'latest_chapter_at': timezone.now().isoformat(),
                'latest_chapters': [
                    {
                        'chapter_number': '372',
                        'chapter_url': 'https://aniverse.fr/read/blue-lock/ch372',
                        'source_chapter_id': 'ch372',
                        'published_at': timezone.now().isoformat(),
                    }
                ],
            }
        ]
        with patch('tracker.views_explore.fetch_source_latest', side_effect=[fake_ani, []]):
            resp = self.client.get(reverse('tracker:explore'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Blue Lock')
        self.assertContains(resp, 'VF')
        self.assertContains(resp, 'Nouveau')
        self.assertNotContains(resp, 'AniVerse')
        self.assertNotContains(resp, 'Asura Scans')

        # 1-click Read from Explore creates Series + ChapterRelease and redirects to Hybrid Reader
        with patch('tracker.source_sync.fetch_anilist_media', return_value=None), patch(
            'tracker.source_sync.resolve_series_metadata', return_value=None
        ):
            resp_read = self.client.post(
                reverse('tracker:explore_read_chapter'),
                {
                    'source_key': 'aniverse',
                    'source_series_id': 'blue-lock',
                    'base_slug': 'blue-lock',
                    'title': 'Blue Lock',
                    'series_url': 'https://aniverse.fr/manga/blue-lock',
                    'cover_url': 'https://cdn.onefy.me/poster.jpg',
                    'series_type': 'manga',
                    'chapter_number': '372',
                    'chapter_url': 'https://aniverse.fr/read/blue-lock/ch372',
                    'source_chapter_id': 'ch372',
                },
            )
        self.assertEqual(resp_read.status_code, 302)
        self.assertIn('/read/blue-lock/chapitre-372/', resp_read['Location'])
