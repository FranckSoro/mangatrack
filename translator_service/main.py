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
from .json_cache import SharedJsonTranslationCache
from .lama_inpainter import get_lama_session
from .ocr_engine import detect_ocr_lines, detect_ocr_lines_in_regions, get_ocr_engine
from .runtime_config import (
    INFERENCE_CONCURRENCY,
    IS_LOW_MEM,
    ONNX_INTRA_THREADS,
    PAGE_CACHE_ITEMS,
    PROFILE_NAME,
    RAW_IMAGE_CACHE_BYTES,
)
from .style_and_inpaint import (
    OCRLine,
    TextBubble,
    clean_bubbles_inpaint,
    decode_image_bytes,
    encode_image_data_uri,
    group_lines_into_bubbles,
    raw_bytes_to_data_uri,
)
from .translator_engine import SUPPORTED_LANGUAGES, translate_bubbles, translate_chapter_bubbles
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
    allow_methods=["*"],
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


class EphemeralBytesCache:
    """Strictly byte-bounded in-memory TTL+LRU cache for raw downloaded page images (never written to disk)."""

    def __init__(self, max_bytes: int = 12 * 1024 * 1024, ttl_seconds: int = 300):
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self._store: "OrderedDict[str, tuple[float, bytes]]" = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[bytes]:
        with self._lock:
            item = self._store.get(key)
            if not item:
                return None
            expires_at, data = item
            if time.time() > expires_at:
                self._store.pop(key, None)
                self._total_bytes -= len(data)
                return None
            self._store.move_to_end(key)
            return data

    def set(self, key: str, data: bytes) -> None:
        size = len(data)
        if size > self.max_bytes // 2:
            return
        with self._lock:
            old = self._store.pop(key, None)
            if old:
                self._total_bytes -= len(old[1])
            self._store[key] = (time.time() + self.ttl_seconds, data)
            self._total_bytes += size
            while self._total_bytes > self.max_bytes and self._store:
                _, evicted = self._store.popitem(last=False)
                self._total_bytes -= len(evicted[1])


page_cache = EphemeralPageCache(max_items=PAGE_CACHE_ITEMS, ttl_seconds=300)
raw_image_cache = EphemeralBytesCache(max_bytes=RAW_IMAGE_CACHE_BYTES, ttl_seconds=300)
shared_json_cache = SharedJsonTranslationCache()
# Vercel Hobby (2GB / 1 vCPU): Semaphore(1); Local / multi-core VPS: parallel page inference
_INFERENCE_SEMAPHORE = threading.Semaphore(INFERENCE_CONCURRENCY)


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


class ScanPageRequest(BaseModel):
    image_url: str
    referer: Optional[str] = None
    source_lang: str = "auto"
    target_lang: Optional[str] = None
    chapter_title: Optional[str] = None
    skip_free_text: bool = False
    bypass_cache: bool = False


class TranslateChapterRequest(BaseModel):
    texts: List[str]
    source_lang: str = "auto"
    target_lang: str = "fr"
    chapter_title: Optional[str] = None
    chapter_session_id: Optional[str] = None
    series_synopsis: Optional[str] = None
    series_genres: Optional[str] = None
    previous_context: Optional[List[List[str]]] = None


class RenderPageRequest(BaseModel):
    image_url: str
    referer: Optional[str] = None
    source_lang: str = "auto"
    target_lang: str = "fr"
    detected_lang: str = "en"
    skip_free_text: bool = False
    save_cache: bool = True
    bubbles: List[Dict[str, Any]] = []


def _fetch_image_cached(image_url: str, referer: Optional[str] = None) -> bytes:
    cached = raw_image_cache.get(image_url)
    if cached is not None:
        return cached
    raw_bytes = fetch_image_bytes(image_url, referer)
    raw_image_cache.set(image_url, raw_bytes)
    return raw_bytes


def _serialize_bubble_for_client(b: TextBubble, img_w: int, img_h: int) -> Dict[str, Any]:
    return {
        "id": b.id,
        "x": b.x,
        "y": b.y,
        "w": b.w,
        "h": b.h,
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


def _serialize_scan_bubble(b: TextBubble) -> Dict[str, Any]:
    """Full-fidelity serialization between /api/scan-page and /api/render-page (no second OCR needed!)."""
    return {
        "id": b.id,
        "x": int(b.x),
        "y": int(b.y),
        "w": int(b.w),
        "h": int(b.h),
        "original_text": b.original_text,
        "translated_text": b.translated_text or "",
        "text_color": b.text_color,
        "bg_color": b.bg_color,
        "stroke_color": b.stroke_color,
        "is_complex_bg": bool(b.is_complex_bg),
        "bubble_kind": b.bubble_kind,
        "is_bold": bool(b.is_bold),
        "font_weight": int(b.font_weight),
        "is_uppercase": bool(b.is_uppercase),
        "is_italic": bool(b.is_italic),
        "is_shouting": bool(b.is_shouting),
        "is_vertical": bool(b.is_vertical),
        "align": b.align,
        "avg_line_h": round(float(b.avg_line_h), 2),
        "font_scale": round(float(b.font_scale), 3),
        "parent_bubble_box": [int(v) for v in b.parent_bubble_box] if b.parent_bubble_box else None,
        "parent_text_box": [int(v) for v in b.parent_text_box] if b.parent_text_box else None,
        "lines": [
            {
                "text": ln.text,
                "confidence": round(float(ln.confidence), 3),
                "polygon": [[round(float(pt[0]), 1), round(float(pt[1]), 1)] for pt in ln.polygon],
                "x": int(ln.x),
                "y": int(ln.y),
                "w": int(ln.w),
                "h": int(ln.h),
                "is_vertical": bool(ln.is_vertical),
            }
            for ln in b.lines
        ],
    }


def _deserialize_scan_bubble(d: Dict[str, Any]) -> TextBubble:
    lines = [
        OCRLine(
            text=str(ln.get("text", "")),
            confidence=float(ln.get("confidence", 0.9)),
            polygon=[[float(pt[0]), float(pt[1])] for pt in (ln.get("polygon") or [])],
            x=int(ln.get("x", 0)),
            y=int(ln.get("y", 0)),
            w=int(ln.get("w", 1)),
            h=int(ln.get("h", 1)),
            is_vertical=bool(ln.get("is_vertical", False)),
        )
        for ln in (d.get("lines") or [])
    ]
    pb = d.get("parent_bubble_box")
    pt = d.get("parent_text_box")
    return TextBubble(
        id=int(d.get("id", 0)),
        x=int(d.get("x", 0)),
        y=int(d.get("y", 0)),
        w=int(d.get("w", 1)),
        h=int(d.get("h", 1)),
        original_text=str(d.get("original_text", "")),
        translated_text=str(d.get("translated_text") or d.get("original_text") or ""),
        text_color=str(d.get("text_color") or "#111111"),
        bg_color=str(d.get("bg_color") or "#FFFFFF"),
        stroke_color=d.get("stroke_color"),
        is_complex_bg=bool(d.get("is_complex_bg", False)),
        bubble_kind=str(d.get("bubble_kind") or "bubble"),
        is_bold=bool(d.get("is_bold", False)),
        font_weight=int(d.get("font_weight", 700)),
        is_uppercase=bool(d.get("is_uppercase", False)),
        is_italic=bool(d.get("is_italic", False)),
        is_shouting=bool(d.get("is_shouting", False)),
        is_vertical=bool(d.get("is_vertical", False)),
        align=str(d.get("align") or "center"),
        avg_line_h=float(d.get("avg_line_h", 24.0)),
        font_scale=float(d.get("font_scale", 1.0)),
        parent_bubble_box=(int(pb[0]), int(pb[1]), int(pb[2]), int(pb[3])) if pb and len(pb) == 4 else None,
        parent_text_box=(int(pt[0]), int(pt[1]), int(pt[2]), int(pt[3])) if pt and len(pt) == 4 else None,
        lines=lines,
    )


def _scan_page_bytes(
    raw_bytes: bytes,
    source_lang: str = "auto",
    chapter_title: Optional[str] = None,
    skip_free_text: bool = False,
) -> Dict[str, Any]:
    """Pass 1: Detect bubbles, run OCR, extract visual styles & filter noise — returns compact JSON (no image)."""
    with _INFERENCE_SEMAPHORE:
        img_rgb, _ = decode_image_bytes(raw_bytes)
        img_h, img_w = img_rgb.shape[:2]

        comic_regions = detect_comic_regions(img_rgb)
        if comic_regions is not None:
            ocr_lines = detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint=source_lang)
        else:
            ocr_lines = detect_ocr_lines(img_rgb, lang_hint=source_lang)

        raw_bubbles = group_lines_into_bubbles(img_rgb, ocr_lines, comic_regions=comic_regions)
        bubbles, skipped_reason = filter_bubbles_for_quality(
            raw_bubbles,
            img_w=img_w,
            img_h=img_h,
            source_lang_hint=source_lang,
            chapter_title=chapter_title,
            skip_free_text=skip_free_text,
        )

        scan_bubbles = [_serialize_scan_bubble(b) for b in bubbles]

        del img_rgb
        if IS_LOW_MEM and img_h > 5000:
            gc.collect()

    return {
        "width": img_w,
        "height": img_h,
        "bubbles_count": len(scan_bubbles),
        "skipped_reason": skipped_reason,
        "bubbles": scan_bubbles,
    }


def _render_page_bytes(
    raw_bytes: bytes,
    bubble_dicts: List[Dict[str, Any]],
    target_lang: str = "fr",
    detected_lang: str = "en",
) -> Dict[str, Any]:
    """Pass 3: Erase VO & typeset pre-translated bubbles onto the page without re-running RT-DETR or OCR."""
    bubbles = [_deserialize_scan_bubble(b) for b in bubble_dicts]

    if not bubbles:
        orig_uri = raw_bytes_to_data_uri(raw_bytes)
        if orig_uri:
            return {
                "width": 0,
                "height": 0,
                "detected_lang": detected_lang,
                "target_lang": target_lang,
                "bubbles_count": 0,
                "rendered_on_image": True,
                "bubbles": [],
                "original_image": orig_uri,
                "translated_image": orig_uri,
            }

    with _INFERENCE_SEMAPHORE:
        img_rgb, was_resized = decode_image_bytes(raw_bytes)
        img_h, img_w = img_rgb.shape[:2]

        cleaned_rgb = clean_bubbles_inpaint(img_rgb, bubbles) if bubbles else img_rgb
        typeset_rgb = render_translated_bubbles_onto_image(cleaned_rgb, bubbles) if bubbles else cleaned_rgb

        serialized_bubbles = [_serialize_bubble_for_client(b, img_w, img_h) for b in bubbles]
        orig_uri = (None if was_resized else raw_bytes_to_data_uri(raw_bytes)) or encode_image_data_uri(img_rgb, quality=86)
        translated_uri = orig_uri if not serialized_bubbles else encode_image_data_uri(typeset_rgb, quality=86)

        del img_rgb, cleaned_rgb, typeset_rgb
        if IS_LOW_MEM and img_h > 5000:
            gc.collect()

    return {
        "width": img_w,
        "height": img_h,
        "detected_lang": detected_lang,
        "target_lang": target_lang,
        "bubbles_count": len(serialized_bubbles),
        "rendered_on_image": True,
        "bubbles": serialized_bubbles,
        "original_image": orig_uri,
        "translated_image": translated_uri,
    }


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
        if IS_LOW_MEM and img_h > 5000:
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
        "profile": PROFILE_NAME,
        "inference_concurrency": INFERENCE_CONCURRENCY,
        "onnx_threads": ONNX_INTRA_THREADS,
        "bubble_detector": "rtdetr-comic-int8" if detector_ready else "heuristic",
        "ocr_engine": "rapidocr-onnx",
        "inpainter": "lama-onnx" if lama_ready else "opencv",
        "translator_backend": backend_label,
        "groq_configured": groq_configured,
        "json_cache": shared_json_cache.stats(),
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


@app.post("/api/scan-page")
async def api_scan_page(req: ScanPageRequest):
    """
    Pass 1: Detect bubbles, run OCR, and return compact style+text metadata (no image returned).
    If a shared JSON translation cache hit exists for (image_url, source_lang, target_lang, skip_free_text),
    returns immediately in ~1ms with `already_translated: true` (skipping download, RT-DETR, OCR, and Groq!).
    """
    if req.target_lang and not req.bypass_cache:
        cached = shared_json_cache.get(req.image_url, req.source_lang, req.target_lang, req.skip_free_text)
        if cached is None and req.source_lang != "auto":
            cached = shared_json_cache.get(req.image_url, "auto", req.target_lang, req.skip_free_text)
        if cached is not None:
            return {
                **cached,
                "cache_hit": True,
                "already_translated": True,
            }

    try:
        raw_bytes = await asyncio.to_thread(_fetch_image_cached, req.image_url, req.referer)
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc

    try:
        res = await asyncio.to_thread(
            _scan_page_bytes,
            raw_bytes,
            req.source_lang,
            req.chapter_title,
            req.skip_free_text,
        )
        res["cache_hit"] = False
        res["already_translated"] = False
        return res
    except Exception as exc:
        logger.exception("Page scan error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors de l'analyse de la planche : {exc}"}) from exc


@app.post("/api/translate-chapter")
async def api_translate_chapter(req: TranslateChapterRequest):
    """Pass 2: Translate ALL bubbles of a chapter in 1 contextual Groq LLM request (auto-fallback to Google Translate)."""
    try:
        detected_lang, translations, engine = await asyncio.to_thread(
            translate_chapter_bubbles,
            req.texts,
            req.source_lang,
            req.target_lang,
            req.chapter_session_id,
            req.chapter_title,
            req.series_synopsis,
            req.series_genres,
            req.previous_context,
        )
        return {
            "detected_lang": detected_lang,
            "target_lang": req.target_lang,
            "engine": engine,
            "translations": translations,
        }
    except Exception as exc:
        logger.exception("Chapter translation error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors de la traduction du chapitre : {exc}"}) from exc


@app.post("/api/render-page")
async def api_render_page(req: RenderPageRequest):
    """Pass 3: Erase original text & render pre-translated bubbles onto the page without re-running OCR."""
    try:
        raw_bytes = await asyncio.to_thread(_fetch_image_cached, req.image_url, req.referer)
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc

    try:
        rendered = await asyncio.to_thread(
            _render_page_bytes,
            raw_bytes,
            req.bubbles,
            req.target_lang,
            req.detected_lang,
        )
        # Persist ONLY compact bubble metadata + translated text (~1.5 KB compressed, ZERO image bytes!)
        if req.save_cache and req.image_url and req.target_lang:
            cache_entry = {
                "width": rendered.get("width", 0),
                "height": rendered.get("height", 0),
                "detected_lang": req.detected_lang,
                "bubbles_count": len(req.bubbles),
                "bubbles": req.bubbles,
            }
            shared_json_cache.set(req.image_url, req.source_lang, req.target_lang, req.skip_free_text, cache_entry)
            if req.source_lang != "auto":
                shared_json_cache.set(req.image_url, "auto", req.target_lang, req.skip_free_text, cache_entry)
        return rendered
    except Exception as exc:
        logger.exception("Page render error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors du rendu de la planche : {exc}"}) from exc
