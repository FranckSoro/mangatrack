from __future__ import annotations

from django.core.management.base import BaseCommand

from tracker.models import ScanSource, Series
from tracker.source_sync import (
    auto_match_aniverse_by_title,
    auto_match_aniverse_for_series,
    auto_match_asurascans_for_series,
    ensure_default_sources,
    sync_all_active_links,
    sync_from_latest_feed,
)


class Command(BaseCommand):
    help = 'Synchronise les chapitres disponibles depuis les sources configurées (AniVerse FR, Asura Scans EN).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--latest-only',
            action='store_true',
            help='Synchronisation passive ultra-légère depuis le flux des dernières sorties (recommandé en cron horaire).',
        )
        parser.add_argument(
            '--full-active',
            action='store_true',
            help='Rafraîchit toutes les fiches liées aux séries suivies en statut « En cours ».',
        )
        parser.add_argument(
            '--auto-link',
            action='store_true',
            help='Tente de relier automatiquement les séries suivies à AniVerse (via AniList ID) et Asura Scans.',
        )
        parser.add_argument(
            '--source',
            type=str,
            default='',
            help='Limiter à une source précise (ex. aniverse ou asurascans).',
        )
        parser.add_argument(
            '--pages',
            type=int,
            default=1,
            help='Nombre de pages du flux des dernières sorties à parcourir (mode --latest-only).',
        )
        parser.add_argument(
            '--no-notify',
            action='store_true',
            help='Désactive la création de notifications pendant cette passe.',
        )

    def handle(self, *args, **options):
        ensure_default_sources()
        source_key = (options.get('source') or '').strip().lower()
        emit_notifications = not options.get('no_notify', False)

        if options.get('auto_link'):
            active_series = list(
                Series.objects.filter(user_series__status='en_cours').distinct()
            )
            if not source_key or source_key == 'aniverse':
                matched_ani = auto_match_aniverse_for_series(active_series)
                for s in active_series:
                    if s.source_links.filter(source__key='aniverse').exists():
                        continue
                    try:
                        if auto_match_aniverse_by_title(s):
                            matched_ani += 1
                    except Exception as exc:
                        self.stderr.write(f'[auto-link] AniVerse titre erreur sur {s.title}: {exc}')
                self.stdout.write(self.style.SUCCESS(f'[auto-link] AniVerse : {matched_ani} série(s) reliée(s).'))
            if not source_key or source_key == 'asurascans':
                matched_asura = 0
                for s in active_series:
                    try:
                        if auto_match_asurascans_for_series(s):
                            matched_asura += 1
                    except Exception as exc:
                        self.stderr.write(f'[auto-link] Asura erreur sur {s.title}: {exc}')
                self.stdout.write(self.style.SUCCESS(f'[auto-link] Asura Scans : {matched_asura} série(s) reliée(s).'))

        run_full = bool(options.get('full_active'))
        run_latest = bool(options.get('latest_only')) or (not run_full and not options.get('auto_link'))

        if run_latest:
            keys = [source_key] if source_key else list(
                ScanSource.objects.filter(is_enabled=True).values_list('key', flat=True)
            )
            for key in keys:
                rep = sync_from_latest_feed(
                    key,
                    pages=options.get('pages', 1),
                    emit_notifications=emit_notifications,
                )
                self.stdout.write(
                    f'[latest:{key}] liens={rep.links_checked} +{rep.chapters_added} maj={rep.chapters_updated} '
                    f'notifs={rep.notifications_sent} erreurs={len(rep.errors)}'
                )
                for err in rep.errors:
                    self.stderr.write(f'  - {err}')

        if run_full:
            rep = sync_all_active_links(
                source_key=source_key or None,
                emit_notifications=emit_notifications,
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f'[full-active] liens={rep.links_checked} +{rep.chapters_added} maj={rep.chapters_updated} '
                    f'notifs={rep.notifications_sent} erreurs={len(rep.errors)}'
                )
            )
            for err in rep.errors:
                self.stderr.write(f'  - {err}')
