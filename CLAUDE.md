# MangaTrack — Contexte Technique & Architecture Projet

> Fichier de référence technique synchronisé avec l'architecture actuelle (Django 6 + Microservice FastAPI/ONNX de traduction temps réel).

---

## 1. Vue d'ensemble

**MangaTrack** est une application web Django multi-utilisateurs (isolation stricte par `request.user`) dédiée au suivi et à la lecture traduite à la volée de **mangas, manhwas, manhuas et novels** :

1. **Suivi de lecture (`src/tracker/`)** :
   - Import en 1 clic via **AniList GraphQL** + résolveur canonique multi-sources (`catalog_resolver.py` : synonymes AniList, MangaUpdates, MangaDex, fiche série parente).
   - Chapitres entiers et décimaux (`DecimalField(max_digits=7, decimal_places=2)` ex. `12.5`), incrément rapide HTMX (`+1`), auto-passage au statut *Terminé*, notes `/10`, favoris, notifications HTMX (`hx-swap-oob`) et annuaire de sites.
2. **Studio de traduction & Lecteur plein écran (`src/translator/` + `translator_service/`)** :
   - Pipeline en **3 passes** (`/api/scan-page`, `/api/translate-chapter`, `/api/render-page`) avec pré-scan ONNX anticipé pendant les requêtes LLM.
   - **Zéro stockage permanent d'images** : traitement 100 % en RAM + cache navigateur `IndexedDB` (24 h) + cache partagé SQLite/zlib de métadonnées JSON compressées (14 jours, ~1,5 Ko/page, aucune image).

---

## 2. Stack Technique

| Composant | Technologie |
|---|---|
| Web Backend (`src/`) | Django 6.0.4, Python 3.12+, Gunicorn (`Dockerfile.web`), WhiteNoise |
| Frontend | Django Templates SSR, HTMX 2, Tailwind CSS + DaisyUI, modules JS natifs (`translator_home.js`, `translator_reader.js`) |
| Base de données | PostgreSQL (Supabase) via `psycopg2-binary` (SQLite supporté en local/tests) |
| Stockage couvertures | AWS S3 (`django-storages` + `boto3`, URLs signées 1 h) ou repli automatique sur `mediafiles/` |
| Worker Traduction (`translator_service/`) | FastAPI, Uvicorn, ONNX Runtime (`RT-DETR v2 INT8`, `RapidOCR PP-OCRv6`, `LaMa-ONNX`), OpenCV C++, Pillow, `pyphen` |
| Traduction texte | LLM contextuel **Groq** (`openai/gpt-oss-120b` → `qwen/qwen3.8-27b`) + repli automatique gratuit **Google Translate** |
| Sécurité inter-services | Jetons éphémères signés `HMAC-SHA256` (`TRANSLATOR_API_SECRET`), CORS strict sans wildcard, anti-SSRF par saut & IP-pinning anti-DNS rebinding |
| Déploiement | Web sur **Vercel** (`vercel.json`) et/ou **VPS Docker Compose** (`Dockerfile.web` + `translator_service/Dockerfile` + **Caddy HTTPS**) |

---

## 3. Structure du Dépôt

```text
mangatrack/
├── src/                        # Racine Django (et racine du service web Vercel)
│   ├── build.py                # Build Tailwind CSS + collectstatic
│   ├── manage.py
│   ├── config/                 # settings.py, urls.py, wsgi.py, asgi.py
│   ├── tracker/                # Bibliothèque, AniList, progression, profil, notifications, sites
│   │   ├── models.py           # Genre, Series, UserSeries, ReadingEntry, ReadingSite, Notification
│   │   ├── views.py            # Dashboard, bibliothèque, catalogue AniList, chapitres HTMX
│   │   ├── views_account.py    # Auth, inscription, profil, mot de passe, préférences
│   │   ├── views_community.py  # Notifications HTMX & sites de lecture
│   │   ├── anilist.py          # Client GraphQL AniList avec pool HTTP Keep-Alive & cache
│   │   └── catalog_resolver.py # Résolution canonique multi-catalogues & anti-homonymes
│   ├── translator/             # Studio de traduction & lecteur plein écran façon AniVerse
│   │   ├── models.py           # TranslatedChapter (métadonnées uniquement, 0 image)
│   │   ├── views.py            # Lecteur, historique groupé par série & proxy HMAC poolé
│   │   ├── worker_auth.py      # Génération de jetons HMAC-SHA256 éphémères
│   │   └── library_sync.py     # Rattachement auto, réparation et fusion sans perte de séries
│   ├── static/                 # CSS/JS externes du lecteur + styles.css Tailwind compilé
│   └── templates/              # Layout global & templates d'authentification
├── translator_service/         # Microservice indépendant FastAPI + ONNX Runtime
│   ├── main.py                 # Endpoints 3 passes, caches RAM LRU & annulation client (HTTP 499)
│   ├── runtime_config.py       # Profil matériel auto (LOW_MEM_MODE vs multi-cœurs)
│   ├── auth.py                 # Validation HMAC-SHA256 & origines CORS
│   ├── extractor.py            # Extraction multi-sites, pool HTTP Keep-Alive & anti-SSRF/DNS rebinding
│   ├── bubble_detector.py      # Détection RT-DETR v2 INT8 ONNX + NMS 2 passes
│   ├── ocr_engine.py           # Reconnaissance RapidOCR (PP-OCRv6 par défaut + modèles KO/JA/Latin)
│   ├── image_models.py         # Dataclasses & codecs RAM rapides (OpenCV imdecode/INTER_AREA + WebP)
│   ├── style_and_inpaint.py    # Regroupement spatial, couleurs, lobes doubles & masques CIELAB
│   ├── bubble_cleaner.py       # Nettoyage chirurgical 3 niveaux (CIELAB, surface quadratique 2D, LaMa)
│   ├── lama_inpainter.py       # Inpainting neural LaMa-ONNX à chargement paresseux
│   ├── translator_engine.py    # Traduction chapitre Groq + mémoire glissante + fallback Google MT
│   ├── font_manager.py         # Sélection typographique par ton/forme & largeurs FreeType mémoïsées
│   ├── typesetter.py           # Mise en page équilibrée (DP + pyphen) & supersampling local 2x
│   ├── json_cache.py           # Cache partagé SQLite WAL + zlib (14 jours, 0 image)
│   └── tests/                  # Suite unitaire sécurité, pipeline image et cache
├── Dockerfile.web              # Conteneur production Gunicorn pour Django
├── vercel.json                 # Configuration Vercel Services (Django)
├── pyproject.toml              # Dépendances Python web
├── requirements.txt            # Dépendances production figées
├── requirements-dev.txt        # Dépendances développement local
└── .env.example                # Modèle des variables d'environnement
```

---

## 4. Commandes Clés

### Développement local
```bash
# Terminal 1 — Worker de traduction (port 8001)
uvicorn translator_service.main:app --host 127.0.0.1 --port 8001 --reload

# Terminal 2 — Application Django (port 8000)
cd src
python manage.py runserver
```

### Tests & Qualité
```bash
# Tests unitaires du microservice (depuis la racine)
python -m unittest discover -s translator_service/tests -v

# Tests Django sur SQLite en mémoire (sans toucher à PostgreSQL/Supabase)
cd src
DATABASE_URL=sqlite:///:memory: python manage.py test -v 2

# Vérification de sécurité production Django
python manage.py check --deploy
```

---

## 5. Règles d'Architecture & Sécurité à Préserver

- **Isolation utilisateur stricte** : filtrer systématiquement `UserSeries`, `ReadingEntry`, `TranslatedChapter` et `Notification` sur `request.user`.
- **Zéro hébergement permanent de planches** : ne jamais persister d'images de chapitres dans PostgreSQL, SQLite ou S3.
- **Sécurité réseau du worker** : toute requête sortante dans `translator_service` doit passer par `validate_public_url` et `_SafePublicHTTPTransport` (blocage IPs privées/metadata et connexion directe à l'IP validée).
- **Protection XSS & secrets** : passer les configurations JSON aux templates via `json_script` (jamais `|safe`) et signer les accès directs navigateur → worker via `worker_auth.py` sans exposer `TRANSLATOR_API_SECRET`.
