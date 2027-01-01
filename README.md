# MangaTrack

Application web Django de suivi de lecture de **mangas, manhwas et manhuas**, couplée à un **microservice de traduction et lecteur plein écran temps réel** (zéro image stockée sur serveur).

## Fonctionnalités principales

- **Bibliothèque & import 1-clic AniList** : Recherche instantanée HTMX dans le catalogue local + API GraphQL AniList (couvertures, bannières, synopsis, genres, chapitres totaux).
- **Suivi de lecture rapide & sorties récentes** : Incrément `+1` instantané en HTMX, support des chapitres décimaux (`12.5`), passage automatique au statut *Terminé*, favoris, notes sur 10, filtres *Nouveautés*, et affichage des **2 derniers chapitres disponibles** directement sur chaque carte (badge `Nouveau` pendant 5 jours puis date courte).
- **Catalogue unifié « Pont VF → Traduit en avance »** :
  - Priorité automatique aux chapitres déjà disponibles en **VF** (lecture directe instantanée via proxy RAM, sans OCR ni traduction).
  - Continuité transparente sur les chapitres **Traduit en avance** dès la fin des sorties VF, avec fenêtre de transition intégrée dans le lecteur.
  - Onglet **Explorer (`/explore/`)** listant les sorties récentes en VF et en avance avec suivi & lecture en 1 clic.
  - Notifications différenciées (*VF* vs *Traduit en avance*) avec déduplication intelligente si l'utilisateur a déjà lu le chapitre en avance.
- **Traducteur de chapitres en 3 passes (`translator_service`)** :
  1. **Scan (`RT-DETR v2 ONNX` + `RapidOCR`)** : détection des bulles, boîtes de narration et textes libres, extraction géométrique des couleurs/contours/formes.
  2. **Traduction contextuelle du chapitre** : traduction intégrale en une requête LLM via Groq (avec synopsis/genres AniList et mémoire glissante inter-lots) + repli automatique gratuit sur Google Translate.
  3. **Nettoyage & lettrage BD (`typesetter`)** : effacement chirurgical en 3 niveaux (remplissage CIELAB fermé, surface quadratique de dégradé 2D, ou inpainting neural `LaMa-ONNX`) et composition typographique multi-rôles.
- **Lecteur hybride plein écran (`/read/<series_slug>/chapitre-<num>/`)** : Modes Webtoon (défilement continu) et Manga (page à page), lecture directe VF instantanée ou bascule VO/Traduction, tiroir unifié des chapitres, synchronisation automatique avec la bibliothèque.
- **Zéro stockage permanent d'images** : Streaming 100 % RAM pour les planches VF, cache navigateur `IndexedDB` (24 h) côté client + cache partagé SQLite/zlib de métadonnées JSON compressées (14 jours, ~1,5 Ko/page, aucune image) côté worker.

## Architecture & Stack Technique

| Composant | Technologie |
|---|---|
| Application Web (`src/`) | Django 6.0.4, HTMX 2, Tailwind CSS + DaisyUI, WhiteNoise |
| Base de données | PostgreSQL (Supabase) via `psycopg2-binary` |
| Stockage couvertures | AWS S3 (`django-storages` + `boto3`), repli local automatique (`mediafiles/`) |
| Worker Traduction (`translator_service/`) | FastAPI, Uvicorn, ONNX Runtime (`RT-DETR`, `RapidOCR`, `LaMa`), OpenCV, Pillow, `pyphen` |
| Sécurité inter-services | Jetons éphémères signés `HMAC-SHA256` (`TRANSLATOR_API_SECRET`), CORS restreint, anti-SSRF par saut & anti-DNS rebinding |
| Déploiement | Web Django sur **Vercel** (`vercel.json`) ou Docker (`Dockerfile.web`) · Worker sur **VPS (Caddy HTTPS)** ou Docker (`translator_service/Dockerfile`) |

## Structure du dépôt

```text
mangatrack/
├── src/                        # Application Django (racine du service web Vercel)
│   ├── build.py                # Script de build Vercel (Tailwind + collectstatic)
│   ├── manage.py
│   ├── config/                 # settings.py, urls.py, wsgi.py, .env
│   ├── tracker/                # Bibliothèque, AniList, progression, Explorer, synchro sources
│   │   ├── models.py           # Series, UserSeries, ScanSource, SeriesSourceLink, ChapterRelease, TranslationUsageEvent
│   │   ├── views.py            # Vues bibliothèque, dashboard, catalogue AniList & chapitres
│   │   ├── views_explore.py    # Onglet Explorer (/explore/), sorties récentes & suivi 1-clic
│   │   ├── views_account.py    # Authentification, profil, préférences (notifs VF / avance)
│   │   ├── views_community.py  # Notifications HTMX & sites de lecture
│   │   ├── unified_chapters.py # Moteur unifié VF > Traduit en avance & détection de pont
│   │   ├── source_sync.py      # Matching AniList/titres, upsert incrémental & notifications
│   │   ├── sources_client.py   # Client HTTP HMAC Keep-Alive vers /api/sources/*
│   │   └── management/commands/sync_sources.py # CLI cron de synchronisation des sources
│   ├── translator/             # Interface studio, lecteur hybride plein écran & synchro bibliothèque
│   │   ├── models.py           # Historique léger (métadonnées uniquement)
│   │   ├── views.py            # Lecteur hybride (/read/<slug>/chapitre-<num>/), proxy RAM & traduction
│   │   ├── worker_auth.py      # Signature HMAC des jetons worker
│   │   └── library_sync.py     # Rattachement automatique aux séries AniList
│   └── static/                 # CSS/JS du lecteur & feuille Tailwind compilée
├── translator_service/         # Microservice FastAPI de traduction & connecteurs multi-sources
│   ├── main.py                 # API FastAPI (/api/extract, /api/scan-page, /api/translate-chapter, /api/render-page, /api/sources/*)
│   ├── auth.py                 # Vérification HMAC & origines CORS
│   ├── extractor.py            # Extracteur multi-sites + protection SSRF/redirections/DNS
│   ├── sources/                # Connecteurs dédiés (base, AniVerse FR, Asura Scans EN) + proxy RAM allowlisté
│   ├── bubble_detector.py      # Détecteur RT-DETR ONNX
│   ├── ocr_engine.py           # Moteur RapidOCR ONNX
│   ├── image_models.py         # Modèles OCRLine/TextBubble & codecs WebP en RAM
│   ├── style_and_inpaint.py    # Regroupement spatial, couleurs & masques intérieurs
│   ├── bubble_cleaner.py       # Nettoyage 3-niveaux (solide, dégradé quadratique, LaMa-ONNX)
│   ├── translator_engine.py    # Traduction LLM Groq + fallback Google Translate
│   ├── font_manager.py         # Sélection de polices BD & typographie multilingue
│   ├── typesetter.py           # Mise en page équilibrée (programmation dynamique) & rendu 2x
│   ├── json_cache.py           # Cache JSON compressé SQLite/zlib (14 jours, 0 image)
│   └── tests/                  # Tests unitaires et sécurité du microservice
├── Dockerfile.web              # Conteneur Gunicorn multi-threads pour Django
├── vercel.json                 # Configuration Vercel Services (Django)
├── pyproject.toml              # Dépendances web Python (prod + extra [dev])
├── requirements.txt            # Dépendances web de production figées
├── requirements-dev.txt        # Dépendances de développement local
├── docs/                       # Analyses techniques du projet
│   ├── ANALYSE.md              # Architecture, chiffres clés, points forts, risques & recommandations
│   ├── OPTIMISATION-TRADUCTION.md # Diagnostic latence (serveur vs code) & plan d'optimisation
│   └── AMELIORATIONS.md        # Observabilité, CI/CD, quotas, email, sauvegardes, tests, monitoring
└── .env.example                # Modèle des variables d'environnement
```

## Documentation & Analyses

Analyses techniques du projet (état au 02/01/2027) :

- **[Analyse technique](docs/ANALYSE.md)** — architecture, chiffres clés, points forts, risques et recommandations.
- **[Optimisation de la traduction](docs/OPTIMISATION-TRADUCTION.md)** — diagnostic de la latence (serveur vs code) et plan d'optimisation.
- **[Améliorations transverses](docs/AMELIORATIONS.md)** — observabilité, CI/CD, anti-abus/quotas, email, sauvegardes, tests, monitoring.

## Installation en local

> **Important** : nommez votre environnement virtuel `.venv` (et non `.env`) pour éviter toute confusion avec un fichier de variables d'environnement. Le fichier de configuration lu par Django se place dans `src/config/.env`.

1. **Créer l'environnement virtuel et installer les dépendances**
   ```bash
   python -m venv .venv
   # Windows PowerShell :
   .\.venv\Scripts\Activate.ps1
   # Linux / macOS :
   source .venv/bin/activate

   pip install -r requirements-dev.txt
   pip install -r translator_service/requirements.txt
   ```

2. **Configurer `src/config/.env`**
   Copiez `.env.example` vers `src/config/.env` et renseignez `SECRET_KEY`, `DATABASE_URL` (ou `sqlite:///db.sqlite3` en local) ainsi que `TRANSLATOR_API_SECRET` si souhaité.

3. **Initialiser la base de données**
   ```bash
   cd src
   python manage.py migrate
   python manage.py loaddata tracker/fixtures/genres.json
   python manage.py createsuperuser
   ```

4. **Démarrer les deux services**
   - Terminal 1 (microservice de traduction sur le port `8001`) :
     ```bash
     uvicorn translator_service.main:app --host 127.0.0.1 --port 8001 --reload
     ```
   - Terminal 2 (application web Django sur le port `8000`) :
     ```bash
     cd src
     python manage.py runserver
     ```

## Synchronisation automatique des chapitres (`sync_sources`)

La commande Django `sync_sources` alimente les catalogues de chapitres (VF et chapitres en avance) sans stocker aucune image :

```bash
cd src
# Rattrapage rapide via les flux de sorties récentes (recommandé en cron horaire)
python manage.py sync_sources --latest-only

# Synchronisation complète de toutes les séries suivies (recommandé 2x/jour)
python manage.py sync_sources --full-active

# Rattachement automatique initial des séries sans lien source
python manage.py sync_sources --auto-link --no-notify
```

## Tests & Vérifications

```bash
# Tests Django (tracker + translator, sur SQLite en mémoire)
cd src
DATABASE_URL=sqlite:///:memory: python manage.py test tracker translator -v 2

# Vérification de sécurité de déploiement Django
python manage.py check --deploy

# Tests unitaires du microservice translator_service (depuis la racine)
cd ..
python -m unittest discover -s translator_service/tests -v
```

## Déploiement en production

1. **Stack complète VPS (Docker Compose + Caddy HTTPS)** :
   - Services `web` (`Dockerfile.web`, Gunicorn), `translator` (`translator_service/Dockerfile`, FastAPI/ONNX) et `caddy` (HTTPS automatique).
   - Cron recommandé sur l'hôte VPS pour rafraîchir automatiquement les sorties via `docker exec mangatrack_web python manage.py sync_sources --latest-only` (toutes les heures) et `--full-active` (2x/jour).
2. **Django sur Vercel** (`vercel.json`, racine `src/`, optionnel / miroir) :
   - Configurer `SECRET_KEY` (50+ caractères aléatoires), `DEBUG=False`, `DATABASE_URL`, `ALLOWED_HOSTS`, `TRANSLATOR_SERVICE_URL`, `TRANSLATOR_PUBLIC_URL`, et `TRANSLATOR_API_SECRET`.
   - Les en-têtes HTTPS (`HSTS`, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`) s'activent automatiquement lorsque `DEBUG=False`.
3. **Worker `translator_service`** :
   - Renseigner le même `TRANSLATOR_API_SECRET`, `CORS_ALLOWED_ORIGINS`, et optionnellement `GROQ_API_KEY`.
   - Le profil matériel (`runtime_config.py`) détecte automatiquement les cœurs CPU disponibles ou le mode basse mémoire (`LOW_MEM_MODE=1`).

## Licence

Projet sous licence [MIT](LICENSE).
