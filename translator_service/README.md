---
title: MangaTrack Translator Worker
emoji: 🎌
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# MangaTrack Translator Service (Open-Source, 0 € d'API)

Microservice Python FastAPI indépendant qui :
1. Extrait les planches d'un chapitre depuis une URL (MangaDex API, thèmes scanlation Madara/MangaStream/Webtoon, HTML générique, protection SSRF).
2. Détecte les bulles et lit le texte via **RapidOCR** (ONNX, rapide sur CPU, multilingue EN/KO/JA/ZH/FR).
3. Extrait les **couleurs exactes du texte, du contour et du fond** par analyse de pixels OpenCV (sans IA).
4. Nettoie les bulles unies par remplissage net et reconstruit les décors complexes derrière le texte via **LaMa-ONNX** (`Carve/LaMa-ONNX`, téléchargé automatiquement dans `models/`).
5. Traduit avec **0 € d'API** (`deep-translator` gratuit par défaut, ou `ollama` / `libretranslate` via `TRANSLATOR_BACKEND`).
6. **Ne stocke aucune image sur disque** (cache éphémère en RAM uniquement, 15 min max).

## Lancer en local

```bash
uvicorn translator_service.main:app --host 127.0.0.1 --port 8001 --reload
```

Dans Django (`src/config/.env`) :
```env
TRANSLATOR_SERVICE_URL=http://127.0.0.1:8001
```

## Activer un LLM local gratuit (optionnel)

```env
TRANSLATOR_BACKEND=ollama
OLLAMA_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen2.5:7b
```

## Déployer gratuitement sur Hugging Face Spaces (Docker) ou sur VPS

Le [Dockerfile](Dockerfile) est prêt à l'emploi sur le port `7860` (port par défaut de Hugging Face Spaces).
Une fois déployé, il suffit de renseigner `TRANSLATOR_SERVICE_URL=https://votre-space.hf.space` dans les variables d'environnement Vercel de MangaTrack.
