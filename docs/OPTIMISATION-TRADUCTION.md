# Optimisation de la traduction MangaTrack — diagnostic & plan

## 1. Réponse directe à ta question

> « Est-ce le serveur ou le code ? Pourquoi le local est plus rapide que le VPS ? »

**C'est surtout le serveur, aggravé par un réglage "low-mem" volontairement très prudent.** Le code, lui, est déjà correctement pensé (caches, batching, SSRF-safe, HMAC…). Le VPS a un profil « Vercel low-mem » qui désactive une grosse partie des optimisations, alors que ta machine locale utilise le profil « multicœur » complet.

En clair :

| | Ton PC (local) | VPS AniVerse |
|---|---|---|
| CPU | i7-9750H — **6 cœurs / 12 threads** | **2 vCPU** Haswell (sans TSX) |
| RAM | **32 Go** | ~2 Go (conteneur plafonné **1550 Mo**) |
| Profil actif | `local-multicore` | `vercel-low-mem` (`LOW_MEM_MODE=1`) |
| Inférences en parallèle | jusqu'à **3** | **1** (tout est sérialisé) |
| Threads ONNX | **4** par page | **2** (les 2 cœurs) |
| Cache image décodée | **96 Mo** | **0 Mo (désactivé)** |
| Cache image brute | 128 Mo | 12 Mo |
| Cache de pages | 24 pages | 6 pages |
| Arena mémoire ONNX | activée | désactivée |

→ Sur le VPS, chaque page est traitée **une par une, sur 2 cœurs**, avec les caches quasi coupés. Sur ton PC, le travail est **parallélisé sur 12 threads** avec les caches actifs. C'est l'écart que tu ressens.

---

## 2. D'où vient la latence (2 sources distinctes)

### Source A — Le pipeline CPU/ONNX (liée au matériel)
Pour chaque page : détection des bulles (RT-DETR) → OCR (RapidOCR) → nettoyage/inpainting (éventuellement LaMa) → mise en page/typesetting → encodage/décodage image.

C'est **du calcul CPU pur** : plus tu as de cœurs et plus c'est parallélisé, plus c'est rapide. C'est la **cause dominante** de l'écart VPS ↔ local.

### Source B — L'appel LLM Groq (indépendant du serveur)
Le modèle par défaut `openai/gpt-oss-120b` est gros et lent à générer. Cette latence (réseau + génération) est **la même sur ton PC et sur le VPS** : ce n'est pas elle qui crée l'écart, mais elle pèse sur les deux.

> Le fallback **Google Translate** est plus rapide mais de moins bonne qualité (pas de retouche contextuelle du texte).

### Source C — Le pipeline HTTP en 3 passes (aggravée par les caches coupés)
Une lecture passe par **scan → traduction → rendu**, en 3 requêtes HTTP. Sans cache, chaque passe **retélécharge et redécode** la page. Le cache `decoded_image_cache` sert justement de pont entre le scan et le rendu… et il est **désactivé** sur le VPS (0 Mo).

---

## 3. Plan d'optimisation (classé par risque / impact)

### 🟢 A — Réglage de config sur le VPS (faible risque, à faire en premier)

À modifier dans `/opt/mangatrack-worker/docker-compose.yml`, service `translator` (env). Ce sont de simples variables, sans toucher au code :

| Variable | Actuel (VPS) | Proposé | Effet attendu | Risque mémoire |
|---|---|---|---|---|
| `DECODED_IMAGE_CACHE_MB` | *(0, désactivé)* | **48** | Le rendu ne redécode plus l'image (passe 3). Gros gain sur les 3 passes. | ~48 Mo |
| `RAW_IMAGE_CACHE_MB` | 12 | **32** | Moins de retéléchargement depuis le CDN source. | ~20 Mo de plus |
| `PAGE_CACHE_ITEMS` | 6 | **12** | Meilleur cache de pages récentes. | faible |
| `ONNX_INTRA_THREADS` | 2 | **2** (conserver) | Utilise déjà les 2 cœurs. | — |
| `INFERENCE_CONCURRENCY` | 1 | **1** (conserver) | Sur 2 vCPU, paralléliser ferait se disputer les cœurs. | — |

> ⚠️ Avant d'appliquer : vérifier la marge mémoire réelle avec `docker stats --no-stream mangatrack_translator`. Si le conteneur est déjà proche des 1550 Mo, commencer par des valeurs plus basses (`DECODED_IMAGE_CACHE_MB=32`, `RAW_IMAGE_CACHE_MB=24`).
>
> ✅ **Appliqué le 01/01/2027** : `DECODED_IMAGE_CACHE_MB=64`, `RAW_IMAGE_CACHE_MB=64`, `PAGE_CACHE_ITEMS=12` (sauvegarde `docker-compose.yml.bak-20270101`). `INFERENCE_CONCURRENCY=1` et `ONNX_INTRA_THREADS=2` conservés (corrects pour 2 vCPU).

### 🟡 B — Optimisations code (risque moyen, impact réel)

1. **Préchargement des pages suivantes** dans `translator_reader.js` : lancer le scan/traduction de la page N+1 pendant que l'utilisateur lit la page N. Gain perçu énorme (la latence disparaît derrière la lecture). ✅ **Déjà en place** (traitement plein chapitre avec chevauchement scan/traduction, `RAMP_SIZES=[1,3,6,8]`).
2. **Modèle Groq plus rapide** : passer à `qwen/qwen3.8-27b` (déjà en fallback) comme modèle principal, ou réduire le `reasoning_effort` du `gpt-oss-120b`. Moins de latence de génération, qualité légèrement moindre.
3. **Fallback Google Translate plus agressif** quand la vitesse prime (option "mode rapide" côté lecteur).
4. **Augmenter `READER_CONCURRENCY`** (actuellement 2 en public) si on veut plus de parallélisme côté frontal.

### 🔴 C — Upgrade serveur (structurel, réponse de fond)

C'est la vraie solution si tu veux la vitesse du local en ligne : passer le VPS à **4 vCPU / 4 Go RAM** (voire plus). À ce stade, le profil non-low-mem s'activera automatiquement (`INFERENCE_CONCURRENCY`, caches 128/96 Mo, arena ONNX…) et le comportement se rapprochera de ton PC.

---

## 4. Recommandation

1. **Commence par A** (5 minutes, zéro risque si on vérifie la RAM) : tu récupères déjà une partie de l'écart.
2. **Ajoute B.1** (préchargement) : c'est l'optimisation qui se « ressent » le plus côté utilisateur.
3. **Envisage C** si le résultat n'est toujours pas satisfaisant : seul un VPS plus musclé supprimera le goulet CPU de fond.

> Note : je n'ai pas encore lancé de benchmark chiffré. Avant/après chaque changement, on peut mesurer avec `bench_local.py` (local et VPS) pour quantifier le gain réel.
