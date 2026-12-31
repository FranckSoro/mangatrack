---
title: MangaTrack Translator Worker
emoji: 🎌
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# MangaTrack Translator Service

Microservice Python FastAPI indépendant dédié à l'extraction, la traduction et le lettrage BD temps réel :

1. **Extraction sécurisée & Connecteurs multi-sources (`extractor.py`, `sources/`)** : Connecteurs dédiés FR/EN (AniVerse Next.js RSC, Asura Scans Astro), API officielle MangaDex, thèmes Madara/MangaStream/Webtoon et HTML générique, limitation de débit par domaine (`1.25s`), proxy d'images RAM allowlisté (`/api/sources/proxy-image`), validation anti-SSRF sur chaque redirection HTTP et protection anti-DNS rebinding au niveau socket.
2. **Détection & OCR (`bubble_detector.py`, `ocr_engine.py`)** : Détection de bulles/textes libres via **RT-DETR v2 ONNX** + reconnaissance **RapidOCR ONNX** multilingue.
3. **Nettoyage en 3 niveaux (`style_and_inpaint.py`, `bubble_cleaner.py`)** :
   - Niveau 1 : masque intérieur CIELAB fermé + remplissage uniforme net
   - Niveau 2 : reconstruction mathématique 2D des dégradés lisses (< 2 ms)
   - Niveau 3 : inpainting neural **LaMa-ONNX** sur les décors complexes/translucides
4. **Traduction contextuelle (`translator_engine.py`)** : Traduction intégrale d'un chapitre en une requête LLM **Groq** (avec synopsis/genres AniList et contexte glissant) + bascule automatique gratuite sur **Google Translate**.
5. **Lettrage BD multilingue (`font_manager.py`, `typesetter.py`)** : Polices open-source par rôle (dialogue, cri, pensée, narration, système, murmure), césure syllabique `pyphen`, équilibrage par programmation dynamique et rendu supersamplé 2x.
6. **Zéro stockage d'images** : Cache mémoire LRU borné + cache partagé SQLite/zlib de métadonnées JSON (14 jours, zéro octet d'image).
7. **Authentification & CORS (`auth.py`)** : Protection de `/api/*` par jetons signés `HMAC-SHA256` (`TRANSLATOR_API_SECRET`) et liste blanche `CORS_ALLOWED_ORIGINS`.

## Lancer en local

```bash
uvicorn translator_service.main:app --host 127.0.0.1 --port 8001 --reload
```

Variables d'environnement recommandées en production :

```env
TRANSLATOR_API_SECRET=meme-secret-que-django
CORS_ALLOWED_ORIGINS=https://mangatrackk.vercel.app
GROQ_API_KEY=gsk_...
```

## Lancer les tests unitaires

```bash
python -m unittest discover -s translator_service/tests -v
```
