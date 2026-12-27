"""
MangaTrack Open-Source Manga/Webtoon Translation Microservice (FastAPI).
- Zero paid APIs
- Zero permanent image storage (ephemeral in-memory LRU cache only)
- Preserves speech bubble colors, outlines, and layout
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .bubble_detector import DEFAULT_DETECTOR_PATH, detect_comic_regions, get_bubble_detector_session
from .extractor import ExtractionError, extract_chapter_from_url, fetch_image_bytes
from .filters import filter_bubbles_for_quality
from .lama_inpainter import get_lama_session
from .ocr_engine import detect_ocr_lines, detect_ocr_lines_in_regions, get_ocr_engine
from .style_and_inpaint import (
    clean_bubbles_inpaint,
    decode_image_bytes,
    encode_image_data_uri,
    group_lines_into_bubbles,
    raw_bytes_to_data_uri,
)
from .translator_engine import SUPPORTED_LANGUAGES, translate_bubbles
from .typesetter import render_translated_bubbles_onto_image

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Preload lightweight ONNX models (RT-DETR + OCR); keep LaMa lazy to stay comfortably under 2GB RAM."""
    def _warmup():
        try:
            get_bubble_detector_session()
            get_ocr_engine("en")
            logger.info("Core ONNX models preloaded (LaMa loads lazily on complex artwork).")
        except Exception as exc:
            logger.warning("Model warmup skipped: %s", exc)

    asyncio.create_task(asyncio.to_thread(_warmup))
    yield


app = FastAPI(
    title="MangaTrack Translator Worker",
    version="1.0.0",
    description="Open-source manga/webtoon bubble translator (zero paid API, zero permanent image storage).",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


class EphemeralPageCache:
    """Strictly in-memory TTL+LRU cache (never written to disk)."""

    def __init__(self, max_items: int = 40, ttl_seconds: int = 900):
        self.max_items = max_items
        self.ttl_seconds = ttl_seconds
        self._store: "OrderedDict[str, tuple[float, Dict[str, Any]]]" = OrderedDict()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        item = self._store.get(key)
        if not item:
            return None
        expires_at, payload = item
        if time.time() > expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return payload

    def set(self, key: str, payload: Dict[str, Any]) -> None:
        self._store[key] = (time.time() + self.ttl_seconds, payload)
        self._store.move_to_end(key)
        while len(self._store) > self.max_items:
            self._store.popitem(last=False)


page_cache = EphemeralPageCache(max_items=6, ttl_seconds=300)
# Serialize heavy ONNX/image processing per container instance so tall webtoon strips never OOM (SIGKILL 137)
_INFERENCE_SEMAPHORE = threading.Semaphore(1)


class ExtractRequest(BaseModel):
    url: str


class TranslatePageRequest(BaseModel):
    image_url: str
    referer: Optional[str] = None
    source_lang: str = "auto"
    target_lang: str = "fr"
    chapter_title: Optional[str] = None
    chapter_session_id: Optional[str] = None
    series_synopsis: Optional[str] = None
    series_genres: Optional[str] = None
    skip_free_text: bool = False


def _process_page_bytes(
    raw_bytes: bytes,
    source_lang: str = "auto",
    target_lang: str = "fr",
    chapter_title: Optional[str] = None,
    skip_free_text: bool = False,
    chapter_session_id: Optional[str] = None,
    series_synopsis: Optional[str] = None,
    series_genres: Optional[str] = None,
) -> Dict[str, Any]:
    """Run full manga pipeline on a single page purely in RAM."""
    digest = hashlib.sha256(raw_bytes).hexdigest()
    title_key = hashlib.md5((chapter_title or "").encode("utf-8")).hexdigest()[:8]
    cache_key = f"{digest}:{source_lang}:{target_lang}:{title_key}:{int(skip_free_text)}"
    cached = page_cache.get(cache_key)
    if cached is not None:
        return cached

    with _INFERENCE_SEMAPHORE:
        img_rgb, was_resized = decode_image_bytes(raw_bytes)
        img_h, img_w = img_rgb.shape[:2]

        # 1. Dedicated manga/webtoon bubble + free-text detector (RT-DETR ONNX)
        comic_regions = detect_comic_regions(img_rgb)

        # 2. Native-resolution OCR directly on RT-DETR bubble crops + empty dark-panel narration fallback
        if comic_regions is not None:
            ocr_lines = detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint=source_lang)
        else:
            ocr_lines = detect_ocr_lines(img_rgb, lang_hint=source_lang)

        # 3. Group OCR lines into comic bubbles guided by RT-DETR regions
        raw_bubbles = group_lines_into_bubbles(img_rgb, ocr_lines, comic_regions=comic_regions)

        # 4. Smart quality filtering (skip credit banners, title logos, studio credits, stray noise)
        bubbles, skipped_reason = filter_bubbles_for_quality(
            raw_bubbles,
            img_w=img_w,
            img_h=img_h,
            source_lang_hint=source_lang,
            chapter_title=chapter_title,
            skip_free_text=skip_free_text,
        )

        detected_lang = source_lang if source_lang != "auto" else "en"
        if bubbles:
            raw_texts = [b.original_text for b in bubbles]
            detected_lang, translated_texts = translate_bubbles(
                raw_texts,
                source_lang=source_lang,
                target_lang=target_lang,
                chapter_session_id=chapter_session_id,
                chapter_title=chapter_title,
                series_synopsis=series_synopsis,
                series_genres=series_genres,
            )
            for bubble, tr_text in zip(bubbles, translated_texts):
                bubble.translated_text = tr_text

        # 5. Clean bubbles (solid fill on white bubbles, LaMa-ONNX on artwork/dark horror bubbles)
        cleaned_rgb = clean_bubbles_inpaint(img_rgb, bubbles) if bubbles else img_rgb

        # 6. Render translated text DIRECTLY into the real bubble shape (oval/diamond wrap, TTF fonts, glow)
        typeset_rgb = render_translated_bubbles_onto_image(cleaned_rgb, bubbles) if bubbles else cleaned_rgb

        serialized_bubbles: List[Dict[str, Any]] = []
        for b in bubbles:
            serialized_bubbles.append(
                {
                    "id": b.id,
                    "x": b.x,
                    "y": b.y,
                    "w": b.w,
                    "h": b.h,
                    # Percentage coordinates for crisp responsive HTML/CSS bubble overlay
                    "x_pct": round((b.x / img_w) * 100, 3),
                    "y_pct": round((b.y / img_h) * 100, 3),
                    "w_pct": round((b.w / img_w) * 100, 3),
                    "h_pct": round((b.h / img_h) * 100, 3),
                    "original_text": b.original_text,
                    "translated_text": b.translated_text or b.original_text,
                    "text_color": b.text_color,
                    "bg_color": b.bg_color,
                    "stroke_color": b.stroke_color,
                    "is_complex_bg": b.is_complex_bg,
                    "bubble_kind": b.bubble_kind,
                    "is_bold": b.is_bold,
                    "font_weight": b.font_weight,
                    "is_uppercase": b.is_uppercase,
                    "is_italic": b.is_italic,
                    "is_shouting": b.is_shouting,
                    "is_vertical": b.is_vertical,
                    "align": b.align,
                    "avg_line_h_pct": round((b.avg_line_h / img_h) * 100, 4),
                    "font_scale": b.font_scale,
                }
            )

        # Reuse original bytes directly (zero re-encoding cost!) whenever image wasn't resized
        orig_uri = (None if was_resized else raw_bytes_to_data_uri(raw_bytes)) or encode_image_data_uri(img_rgb, quality=86)
        translated_uri = orig_uri if not serialized_bubbles else encode_image_data_uri(typeset_rgb, quality=86)

        del img_rgb, cleaned_rgb, typeset_rgb
        if img_h > 5000:
            gc.collect()

    payload = {
        "width": img_w,
        "height": img_h,
        "detected_lang": detected_lang,
        "target_lang": target_lang,
        "bubbles_count": len(serialized_bubbles),
        "skipped_reason": skipped_reason,
        "rendered_on_image": True,
        "bubbles": serialized_bubbles,
        "original_image": orig_uri,
        "translated_image": translated_uri,
    }
    page_cache.set(cache_key, payload)
    return payload


@app.get("/")
@app.get("/health")
@app.get("/worker/health")
def health():
    from .lama_inpainter import DEFAULT_MODEL_PATH
    lama_ready = DEFAULT_MODEL_PATH.exists()
    detector_ready = DEFAULT_DETECTOR_PATH.exists()
    groq_configured = bool((os.getenv("GROQ_API_KEY") or "").strip())
    backend_label = "groq+google_fallback" if groq_configured else os.getenv("TRANSLATOR_BACKEND", "free_google")
    return {
        "status": "ok",
        "bubble_detector": "rtdetr-comic-int8" if detector_ready else "heuristic",
        "ocr_engine": "rapidocr-onnx",
        "inpainter": "lama-onnx" if lama_ready else "opencv",
        "translator_backend": backend_label,
        "groq_configured": groq_configured,
        "supported_languages": SUPPORTED_LANGUAGES,
        "permanent_storage": False,
    }


@app.post("/api/extract")
async def api_extract(req: ExtractRequest):
    try:
        chapter = await asyncio.to_thread(extract_chapter_from_url, req.url)
    except ExtractionError as exc:
        raise HTTPException(
            status_code=422 if not exc.blocked else 403,
            detail={"message": str(exc), "blocked": exc.blocked},
        ) from exc

    return {
        "title": chapter.title,
        "source_url": chapter.source_url,
        "source_site": chapter.source_site,
        "referer": chapter.referer,
        "chapter_number": chapter.chapter_number,
        "next_chapter_url": chapter.next_chapter_url,
        "prev_chapter_url": chapter.prev_chapter_url,
        "pages_count": len(chapter.pages),
        "pages": [asdict(p) for p in chapter.pages],
    }


@app.post("/api/translate-page")
async def api_translate_page(
    request: Request,
    file: Optional[UploadFile] = File(default=None),
    source_lang: str = Form(default="auto"),
    target_lang: str = Form(default="fr"),
    chapter_title: Optional[str] = Form(default=None),
    chapter_session_id: Optional[str] = Form(default=None),
    series_synopsis: Optional[str] = Form(default=None),
    series_genres: Optional[str] = Form(default=None),
    skip_free_text: bool = Form(default=False),
):
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        req = TranslatePageRequest(**body)
        try:
            raw_bytes = await asyncio.to_thread(fetch_image_bytes, req.image_url, req.referer)
        except ExtractionError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc
        src_lang = req.source_lang
        tgt_lang = req.target_lang
        ch_title = req.chapter_title
        ch_sess = req.chapter_session_id
        s_synopsis = req.series_synopsis
        s_genres = req.series_genres
        skip_free = req.skip_free_text
    else:
        if file is None:
            raise HTTPException(status_code=400, detail={"message": "Aucune image fournie."})
        raw_bytes = await file.read()
        if not raw_bytes:
            raise HTTPException(status_code=400, detail={"message": "Fichier image vide."})
        if len(raw_bytes) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail={"message": "Image trop volumineuse (> 15 Mo)."})
        src_lang = source_lang
        tgt_lang = target_lang
        ch_title = chapter_title
        ch_sess = chapter_session_id
        s_synopsis = series_synopsis
        s_genres = series_genres
        skip_free = skip_free_text

    try:
        # Run CPU-heavy ONNX pipeline off the main event loop so /health and requests never freeze!
        return await asyncio.to_thread(
            _process_page_bytes,
            raw_bytes,
            src_lang,
            tgt_lang,
            ch_title,
            skip_free,
            ch_sess,
            s_synopsis,
            s_genres,
        )
    except Exception as exc:
        logger.exception("Page translation error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors du traitement de la planche : {exc}"}) from exc
