"""
Commande Django pour réparer et enrichir automatiquement toutes les fiches `Series` incomplètes
(sans couverture ou sans auteur) via le résolveur canonique multi-sources.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand

from tracker.models import Series
from translator.library_sync import is_series_incomplete, repair_incomplete_series


class Command(BaseCommand):
    help = "Enrichit et répare automatiquement les séries sans couverture ou sans auteur."

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Ignore le cache de refroidissement et retente toutes les séries incomplètes.",
        )
        parser.add_argument(
            "--series-id",
            type=int,
            default=None,
            help="Cibler uniquement une série par son ID.",
        )

    def handle(self, *args, **options):
        force = bool(options["force"])
        only_id = options["series_id"]

        qs = Series.objects.all().order_by("id")
        if only_id is not None:
            qs = qs.filter(pk=only_id)

        candidates = [s for s in qs if is_series_incomplete(s)]
        if not candidates:
            self.stdout.write(self.style.SUCCESS("Toutes les séries de la base sont déjà complètes."))
            return

        repaired_count = 0
        for s in candidates:
            old_id = s.id
            old_title = s.title
            if not Series.objects.filter(pk=old_id).exists():
                continue
            updated_series, ok = repair_incomplete_series(s, force=force)
            if ok:
                repaired_count += 1
                action = "fusionnée vers" if updated_series.id != old_id else "enrichie ->"
                self.stdout.write(
                    self.style.SUCCESS(
                        f"[OK] #{old_id} {old_title!r} {action} #{updated_series.id} {updated_series.title!r} "
                        f"(author={updated_series.author!r}, cover={bool(updated_series.cover_url)}, anilist={updated_series.anilist_id})"
                    )
                )
            else:
                self.stdout.write(
                    self.style.WARNING(f"[SKIP] #{old_id} {old_title!r} : aucune correspondance fiable trouvée.")
                )

        self.stdout.write(
            self.style.SUCCESS(f"Terminé : {repaired_count}/{len(candidates)} série(s) réparée(s).")
        )
