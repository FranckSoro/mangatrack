# Améliorations transverses — MangaTrack

> Analyse complémentaire (02/01/2027). Focus sur **tout ce qui n'est pas la vitesse de traduction** : production, observabilité, sécurité applicative, CI/CD, tests et résilience.
>
> Voir aussi : [Analyse technique](docs/ANALYSE.md) (structure/technique) et [Optimisation de la traduction](docs/OPTIMISATION-TRADUCTION.md) (latence).

## Synthèse en une phrase

L'app est **fonctionnellement complète et bien construite** ; les gains restants sont surtout **côté production** (voir les erreurs, ne pas se faire piller le quota Groq, déployer sans régression, récupérer les données), pas de nouvelles fonctionnalités.

---

## Tableau de priorisation

| Priorité | Chantier | Impact | Effort | Risque |
|---|---|---|---|---|
| 🟢 1 | Observabilité (logs + Sentry) | Haut | Faible | Nul |
| 🟢 1 | CI/CD (tests auto + `check --deploy`) | Haut | Faible | Nul |
| 🟡 2 | Anti-abus / quotas (protège le quota Groq) | Haut | Moyen | Faible |
| 🟡 2 | Email de production (mot de passe oublié) | Moyen | Faible | Nul |
| 🟡 2 | Sauvegardes PostgreSQL | Moyen | Faible | Nul |
| 🔵 3 | Couverture de tests | Moyen | Moyen | Nul |
| 🔵 3 | Monitoring / alerting (uptime) | Moyen | Faible | Nul |
| 🔵 3 | Petits durcissements (venv, modèles ONNX) | Faible | Faible | Nul |

---

## 🟢 1. Observabilité — voir les erreurs en production

**Constat.** `src/config/settings.py` ne définit **aucun bloc `LOGGING`** et n'intègre **aucun outil d'erreur** (pas de Sentry/loguru). Résultat : si le worker ou Django plante en prod, l'erreur est silencieuse — on la découvre par les retours utilisateurs.

**Actions proposées**
1. Ajouter un `LOGGING` standard dans `settings.py` : console en dev, format JSON sur `stdout` en prod (directement lisible dans les logs Vercel).
2. Ajouter `sentry-sdk` + un init dans `settings.py` piloté par une var `SENTRY_DSN` (vide = désactivé), et le même init côté worker FastAPI (`translator_service/`).

> [!TIP]
> C'est le chantier au **meilleur rapport valeur/effort** : quelques lignes, et chaque futur bug devient visible avec sa stacktrace.

---

## 🟢 1. CI/CD — déployer sans régression

**Constat.** Aucun dossier `.github/workflows/` : les **55 tests existants** (29 Django + 26 worker) ne sont **jamais lancés automatiquement**.

**Actions proposées**
1. Créer `.github/workflows/ci.yml` qui, à chaque push/PR :
   - installe les dépendances ;
   - `python manage.py check --deploy` (vérifie la config prod) ;
   - `python manage.py test` (Django) ;
   - `python -m unittest discover -s translator_service/tests` (worker).

> [!NOTE]
> Le `.github` n'existe pas encore dans le dépôt ; c'est un fichier neuf, sans risque pour le code existant.

---

## 🟡 2. Anti-abus / quotas — protéger le quota Groq

**Constat.** Aucun *rate limiting* sur les endpoints coûteux (scan, traduction, rendu). Surtout, le modèle `TranslationUsageEvent` existe déjà (`user`, `series`, `chapter_number`, `source_key`, `is_cache_hit`, `usage_date`) mais **n'est exploité par aucun quota** — c'est une fondation posée… qui n'est pas branchée.

**Lien direct avec la préoccupation quota Groq.** Si un utilisateur (ou un bot) scanne/traduit en boucle, il **consomme le quota Groq** sans limite. Un quota quotidien par utilisateur ferme ce trou tout en gardant l'expérience normale pour un usage humain.

**Actions proposées**
1. *Rate limiting* simple (par utilisateur + IP) sur les endpoints `scan` / `translate` / `render`.
2. Quota quotidien par utilisateur via `TranslationUsageEvent` : d'abord en **mode soft** (on compte + on alerte en admin, sans bloquer), puis blocage au-delà d'un seuil décidé ensemble.

> [!IMPORTANT]
> À calibrer : aucun blocage actif tant que le seuil n'est pas validé. Commencer par la **télémétrie réelle** (remplir `TranslationUsageEvent` sur chaque appel) pour connaître les volumes avant de fixer une limite.

---

## 🟡 2. Email de production — le mot de passe oublié fonctionne

**Constat.** Dans `src/config/settings.py`, `EMAIL_BACKEND` est en **console** par défaut. Sans configuration SMTP, le lien « mot de passe oublié » **ne part jamais**. De plus, ces variables ne sont **pas documentées** dans `.env.example`.

**Actions proposées**
1. Brancher un SMTP (Resend / SendGrid / Postmark, ou un App Password Gmail en attendant).
2. Documenter `EMAIL_*` dans `.env.example`.

---

## 🟡 2. Sauvegardes PostgreSQL

**Constat.** Aucune stratégie de sauvegarde documentée. Supabase a des backups natifs, mais l'état réel n'est pas clarifié.

**Actions proposées**
1. Vérifier la rétention Supabase côté production.
2. Documenter (ou automatiser via un `pg_dump` cron) la sauvegarde si une partie des données est auto-hébergée.

---

## 🔵 3. Couverture de tests

**Constat.** Bonne base (55 tests : sources + service de traduction), mais aucune mesure de couverture ni test d'intégration du flux HMAC complet Django ↔ worker.

**Actions proposées**
1. Ajouter `pytest` + `coverage` pour mesurer.
2. Cibler les vues critiques (`translator/views.py`, `tracker/views.py`) et le flux d'auth HMAC.

---

## 🔵 3. Monitoring / alerting

**Constat.** Aucun contrôle de disponibilité du worker (`/health`) ni du site.

**Actions proposées**
1. Uptime check externe (UptimeRobot / Better Stack) sur `/health` du worker + la home du web, avec alerte mail/Telegram.

---

## 🔵 3. Petits durcissements (repris de l'analyse précédente)

- Renommer le venv `.env` → `.venv` (évite la confusion avec `src/config/.env`).
- Documenter/automatiser le téléchargement des modèles ONNX (`translator_service/models/`, 250 Mo gitignorés).

---

## Recommandation d'ordre

1. **🟢 Observabilité + CI/CD** en premier (peu d'effort, protège tout le reste).
2. **🟡 Anti-abus/quotas** ensuite (répond directement au souci de quota Groq).
3. **🟡 Email + sauvegardes** (stabilité de la vie réelle).
4. **🔵 Tests + monitoring** (confort long terme).
