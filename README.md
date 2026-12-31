# MangaTrack

Application web Django de suivi de lecture de **mangas, manhwas et manhuas**, couplée à un **microservice de traduction et lecteur plein écran temps réel** (zéro image stockée sur serveur).

## Fonctionnalités principales

- **Bibliothèque & import 1-clic AniList** : Recherche instantanée HTMX dans le catalogue local + API GraphQL AniList (couvertures, bannières, synopsis, genres, chapitres totaux).
- **Suivi de lecture rapide** : Incrément `+1` instantané en HTMX, support des chapitres décimaux (`12.5`), passage automatique au statut *Terminé*, favoris, notes sur 10 et historique complet.
- **Traducteur de chapitres en 3 passes (`translator_service`)** :
  1. **Scan (`RT-DETR v2 ONNX` + `RapidOCR`)** : détection des bulles, boîtes de narration et textes libres, extraction géométrique des couleurs/contours/formes.
  2. **Traduction contextuelle du chapitre** : traduction intégrale en une requête LLM via Groq (avec synopsis/genres AniList et mémoire glissante inter-lots) + repli automatique gratuit sur Google Translate.
  3. **Nettoyage & lettrage BD (`typesetter`)** : effacement chirurgical en 3 niveaux (remplissage CIELAB fermé, surface quadratique de dégradé 2D, ou inpainting neural `LaMa-ONNX`) et composition typographique multi-rôles.
- **Lecteur dédié plein écran (`/translator/read/<id>/`)** : Modes Webtoon (défilement continu) et Manga (page à page), bascule VO/Traduction instantanée, navigation chapitre précédent/suivant, synchronisation automatique avec la bibliothèque.
- **Zéro stockage permanent d'images** : Cache navigateur `IndexedDB` (24 h) côté client + cache partagé SQLite/zlib de métadonnées JSON compressées (14 jours, ~1,5 Ko/page, aucune image) côté worker.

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
│   ├── tracker/                # Bibliothèque, AniList, progression, notifications, sites
│   │   ├── models.py
│   │   ├── views.py            # Vues bibliothèque, catalogue AniList & chapitres
│   │   ├── views_account.py    # Authentification, profil, préférences
│   │   └── views_community.py  # Notifications HTMX & sites de lecture
│   ├── translator/             # Interface studio, lecteur plein écran & synchro bibliothèque
│   │   ├── models.py           # Historique léger (métadonnées uniquement)
│   │   ├── views.py            # Proxy unifié & vues lecteur
│   │   ├── worker_auth.py      # Signature HMAC des jetons worker
│   │   └── library_sync.py     # Rattachement automatique aux séries AniList
│   └── static/                 # CSS/JS du lecteur & feuille Tailwind compilée
├── translator_service/         # Microservice FastAPI de traduction de planches
│   ├── main.py                 # API FastAPI (/api/extract, /api/scan-page, /api/translate-chapter, /api/render-page)
│   ├── auth.py                 # Vérification HMAC & origines CORS
│   ├── extractor.py            # Extracteur multi-sites + protection SSRF/redirections/DNS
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
└── .env.example                # Modèle des variables d'environnement
```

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

## Tests & Vérifications

```bash
# Tests Django (tracker + translator)
cd src
python manage.py test

# Vérification de sécurité de déploiement Django
python manage.py check --deploy

# Tests unitaires du microservice translator_service (depuis la racine)
cd ..
python -m unittest discover -s translator_service/tests -v
```

## Déploiement en production

1. **Django sur Vercel** (`vercel.json`, racine `src/`) :
   - Configurer `SECRET_KEY` (50+ caractères aléatoires), `DEBUG=False`, `DATABASE_URL`, `ALLOWED_HOSTS`, `TRANSLATOR_SERVICE_URL`, `TRANSLATOR_PUBLIC_URL`, et `TRANSLATOR_API_SECRET`.
   - Les en-têtes HTTPS (`HSTS`, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`) s'activent automatiquement lorsque `DEBUG=False`.
2. **Worker `translator_service` sur VPS (Docker + Caddy HTTPS)** :
   - Renseigner le même `TRANSLATOR_API_SECRET`, `CORS_ALLOWED_ORIGINS=https://votre-domaine.vercel.app`, et optionnellement `GROQ_API_KEY`.
   - Le profil matériel (`runtime_config.py`) détecte automatiquement les cœurs CPU disponibles ou le mode basse mémoire (`LOW_MEM_MODE=1`).

## Licence

Projet sous licence [MIT](LICENSE).
