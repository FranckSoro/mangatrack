# Analyse technique — MangaTrack

> Analyse technique réalisée le 01/01/2027 sur le dépôt `mangatrack` (branche `main`, commit `4d5643c`).
>
> Voir aussi : [Optimisation de la traduction](docs/OPTIMISATION-TRADUCTION.md) et [Améliorations transverses](docs/AMELIORATIONS.md).

## 1. Résumé exécutif

**MangaTrack** est une application web **Django 6** de suivi de lecture (mangas/manhwas/manhuas/novels) couplée à un **microservice FastAPI + ONNX** de traduction de chapitres en temps réel. C'est un projet **mature et bien architecturé** : la séparation web/worker est nette, la sécurité inter-services est soignée, et la documentation (README, PRODUCT, DESIGN, CLAUDE) est cohérente avec le code réel.

Le produit tient sur **trois piliers** : un tracker personnel (import AniList 1-clic), un **pont VF → « Traduit en avance »** multi-sources, et un **lecteur plein écran + traducteur éphémère** (zéro image stockée durablement).

## 2. Architecture

```mermaid
flowchart LR
    U["Utilisateur\n(navigateur)"] --> WEB["Django 6 + HTMX\nsrc/ (Vercel / Docker)"]
    WEB --> DB[("PostgreSQL\nSupabase")]
    WEB --> S3[("AWS S3\ncouverures")]
    WEB --> ANILIST["AniList GraphQL\nAPI"]
    WEB -->|"HMAC-SHA256\ntokens éphémères"| WORKER["FastAPI + ONNX\ntranslator_service (VPS)"]
    U -->|"jeton HMAC signé\n(TRANSLATOR_PUBLIC_URL)"| WORKER
    WORKER --> SOURCES["AniVerse (FR)\nAsura Scans (EN)\nMangaDex API"]
    WORKER --> GROQ["Groq LLM\n+ Google Translate fallback"]
    WORKER --> MODELS[("ONNX: RT-DETR,\nRapidOCR, LaMa")]
```

| Composant | Rôle | Technologie |
|---|---|---|
| `src/tracker/` | Bibliothèque, AniList, catalogue unifié VF/avance, notifications | Django ORM, HTMX |
| `src/translator/` | Lecteur hybride `/read/…`, proxy RAM, historique | Django + JS natif |
| `translator_service/` | Pipeline 3 passes (scan → traduction → lettrage), connecteurs sources, proxy image | FastAPI, ONNX Runtime, OpenCV |
| `translator_service/sources/` | Connecteurs AniVerse (FR) et Asura Scans (EN) + base générique | httpx, BeautifulSoup |

## 3. Chiffres clés

- **~18 850 lignes** de Python/JS sur **71 fichiers** (hors migrations, `node_modules`, CSS compilé).
- **16 endpoints** dans le microservice (`/api/extract`, `/api/scan-page`, `/api/translate-chapter`, `/api/render-page`, `/api/sources/*`…).
- **2 modèles ONNX** présents localement mais gitignorés : `comic_bubble_detector_int8.onnx` (43 Mo) et `lama_fp32.onnx` (208 Mo).
- **2 sources de scans** : AniVerse (FR, priorité 10) et Asura Scans (EN, priorité 20), + extraction générique (MangaDex API comprise).
- **~20+ commits** récents et ciblés (correctifs OCR, typesetter, RAM/OOM, multi-sources) → développement actif.

## 4. Points forts

1. **Sécurité réseau exemplaire** (`extractor.py`) : anti-SSRF avec validation d'URL, blocage des IP privées/metadata/loopback, et backend HTTP **résistant au DNS rebinding** (`_SafePublicNetworkBackend` connecte le socket à l'IP validée tout en conservant SNI/Host).
2. **Authentification inter-services stateless** (`auth.py` / `worker_auth.py`) : jetons HMAC-SHA256 éphémères `exp.subject.sig` signés côté Django, `TRANSLATOR_API_SECRET` jamais exposé au navigateur.
3. **Proxy image strictement allowlisté** (`/api/sources/proxy-image`) : jamais de proxy ouvert, restreint aux CDN des sources connues + anti-SSRF.
4. **Zéro stockage permanent de planches** : RAM + cache navigateur `IndexedDB` (24 h) + cache SQLite/zlib de métadonnées JSON (14 j, ~1,5 Ko/page).
5. **Anti-bot respecté** : détection des interstitiels Cloudflare/CAPTCHA avec remontée d'erreur propre, **sans jamais contourner** les protections.
6. **Qualité ORM** : prévention des requêtes N+1 (`select_related`, annotations `last_chapter`, `chapters_read_count`), chargement batch en 1 requête (`unified_chapters.py`).
7. **UI marque blanche** : jamais de noms tiers ni mention « IA » dans l'interface (cohérent avec `CLAUDE.md`).
8. **Documentation complète et sincère** : les 4 docs décrivent l'architecture réelle sans dérive.

## 5. Risques & observations

| # | Sévérité | Constat | Détail / impact |
|---|---|---|---|
| 1 | ⚠️ Moyen | **`.env` est un environnement virtuel** (dossier), pas un fichier | Le dossier racine `.env/` contient `Lib/site-packages/…` (venv Python). C'est exactement le piège mis en garde dans le README/`.env.example` (« nommez-le `.venv`, jamais `.env` »). Il est bien gitignoré (pattern `.env/`), mais source de confusion avec `src/config/.env` (le vrai fichier de config, lui aussi présent localement). |
| 2 | ⚠️ Moyen | **Deux CSS Tailwind compilés** | `src/static/css/dist/styles.css` (150 Ko) **et** `src/theme/static/css/dist/styles.css` (140 Ko). Risque de double source de vérité et de styles obsolètes. |
| 3 | ⚠️ Moyen | **Pas de script de téléchargement des modèles ONNX** | `translator_service/models/` (250 Mo) est gitignoré et absent du dépôt. La mise en route du worker VPS/Docker nécessite un step manuel non documenté. |
| 4 | 🔸 Faible | **Fallback Google Translate non officiel** | `deep-translator` + `langdetect` (traduction gratuite, non-API) : fragile face aux changements/limitations côté Google. Acceptable en secours, mais à surveiller. |
| 5 | 🔸 Faible | **Timeout Vercel (55 s) vs pipeline long** | La traduction complète passe par le worker (bien), mais le web sur Vercel doit rester sous la limite de durée ; l'architecture `TRANSLATOR_PUBLIC_URL` atténue déjà ce point. |
| 6 | 🔸 Faible | **`.gitignore` modifié non commité** | Diff supprime `free-claude-code/` / `free-claude-Code/` (nettoyage légitime, à commiter). |
| 7 | 🔸 Faible | **`src/db.sqlite3` présent** | Base SQLite locale de dev (ignorée). Normal, mais à ne pas laisser migrer en prod. |
| 8 | ℹ️ Info | **Domaine réel `mangatrackk.vercel.app`** (double « k ») | Présent en dur dans les origines CORS par défaut (`auth.py`). |
| 9 | ℹ️ Info | **Vues volumineuses** | `translator/views.py` (43 Ko) et `tracker/views.py` (32 Ko) sont gros, mais déjà découpés (`views_explore`, `views_account`, `views_community`). |

## 6. Recommandations (priorisées)

1. **Renommer le venv** `.env` → `.venv` (et recréer l'activation) pour lever toute ambiguïté avec `src/config/.env`. *Coût faible, évite un accident futur.*
2. **Documenter le provisionnement des modèles ONNX** : ajouter un script `translator_service/scripts/download_models.py` (ou une étape Docker `RUN`) avec les URLs/checksums des deux fichiers `.onnx`.
3. **Unifier la compilation Tailwind** : ne garder qu'une seule sortie `dist/styles.css` (probablement celle du `theme` app + `build.py`), supprimer l'autre.
4. **Committer le nettoyage du `.gitignore`** (suppression des entrées `free-claude-code/`).
5. **Surveiller le fallback Google Translate** : envisager un second repli (ex. DeepL API payant en option) si `deep-translator` casse.
6. **Vérifier les tests** : la suite existe (`tracker`, `translator`, `translator_service/tests`) — lancer `python manage.py test` + `python -m unittest discover -s translator_service/tests` pour valider l'état actuel.

## 7. Questions ouvertes

- Le **worker VPS** est-il déjà provisionné avec les modèles ONNX, ou est-ce à faire ?
- Souhaitez-vous que je **renomme le venv** et que je **crée le script de téléchargement des modèles** ?
- Le **domaine de production** est-il bien `mangatrackk.vercel.app`, ou y a-t-il un domaine personnalisé à configurer (`SITE_URL`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`) ?
