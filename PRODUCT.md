# MangaTrack - Product Context

## Users

**Primary users:**
- Manga, manhwa, and manhua enthusiasts who read regularly across languages (EN, KO, JA, ZH -> FR and European languages)
- Ages 18-35, tech-savvy, comfortable with web applications on mobile and desktop
- Value effortless tracking of reading progress and instant access to translated chapters

**Secondary users:**
- Casual readers who want a clean personal bookshelf to remember where they stopped

## Product Purpose

MangaTrack combines two tightly integrated pillars:
1. **Personal Reading Tracker (`tracker`)**:
   - Import series in 1 click via AniList GraphQL or add manually
   - Track read chapters (including decimal chapters like `12.5`), favorites, status, and ratings (1-10)
   - Resume reading immediately from the dashboard spotlight or library cards
2. **Ephemeral Chapter Translator & Progressive Reader (`translator` + `translator_service`)**:
   - Paste a chapter URL or import local pages to read in a fullscreen AniVerse-style Webtoon/Manga reader
   - Real-time ONNX bubble detection, OCR, contextual LLM/MT translation, bubble cleaning, and comic typesetting
   - Automatically syncs translated chapters with the user's MangaTrack library and reading progress
   - **Zero permanent image hosting**: no manga images are stored in PostgreSQL or S3

**Core value proposition:** Read and track any manga or webtoon seamlessly in your language without ever losing your place.

## Anti-references

- **Not a social network:** No public profiles, comments, or community feeds
- **Not a permanent scan archive:** Zero permanent server storage of chapter images (ephemeral RAM + browser IndexedDB only)
- **Not SaaS-cream:** Dark-first Obsidian & Vermilion scan-platform aesthetic, not generic corporate cards
- **Not anime-focused:** Built specifically for manga, manhwa, manhua, and webtoon strips

## Strategic Principles

1. **Personal & private first:** Every library entry and translation history item is strictly scoped to the authenticated user.
2. **Speed & progressive feedback:** Early pages render first (`[1, 1, 2, 3, 4]` startup ramp) while subsequent strips prefetch in the background.
3. **Visual clarity:** Posters and clean fullscreen strips are the primary visual anchors; chrome auto-hides while scrolling.
4. **Zero-friction sync:** Translating a chapter automatically links or imports the series via AniList and updates chapter progress.

## Technical Constraints

- Django 6 server-rendered templates + HTMX + focused vanilla JS modules (no SPA bundler required)
- Tailwind CSS + DaisyUI
- Standalone FastAPI + ONNX Runtime worker (`translator_service`) authenticated via stateless HMAC tokens
- Mobile-first responsive design with dark/light/sepia reader themes
