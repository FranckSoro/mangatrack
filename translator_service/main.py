"""
MangaTrack Open-Source Manga/Webtoon Translation Microservice (FastAPI).
- Zero paid APIs
- Zero permanent image storage (ephemeral in-memory LRU cache only)
- Preserves speech bubble colors, outlines, and layout
"""
from __future__ import annotations

import asyncio
import ctypes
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

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from .auth import (
    extract_request_token,
    get_cors_allowed_origins,
    get_worker_secret,
    is_auth_required,
    verify_worker_auth_token,
)
from .bubble_detector import DEFAULT_DETECTOR_PATH, detect_comic_regions, get_bubble_detector_session
from .extractor import (
    ExtractionError,
    extract_chapter_from_url,
    extract_series_metadata_from_url,
    fetch_image_bytes,
    validate_public_url,
)
from .sources import get_source, is_allowed_proxy_image_url, list_sources
from .filters import filter_bubbles_for_quality
from .json_cache import SharedJsonTranslationCache
from .lama_inpainter import get_lama_session
from .ocr_engine import detect_ocr_lines, detect_ocr_lines_in_regions, get_ocr_engine
from .runtime_config import (
    DECODED_IMAGE_CACHE_BYTES,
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
    if not is_auth_required():
        logger.warning(
            "TRANSLATOR_API_SECRET non configuré : les routes /api/* acceptent les requêtes locales sans jeton."
        )

    def _warmup():
        try:
            get_bubble_detector_session()
            get_ocr_engine("default")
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
    allow_origins=get_cors_allowed_origins(),
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Translator-Token"],
)


@app.middleware("http")
async def enforce_worker_api_auth(request: Request, call_next):
    """Protect all `/api/*` endpoints when `TRANSLATOR_API_SECRET` or `TRANSLATOR_REQUIRE_AUTH` is enabled."""
    if request.method != "OPTIONS" and request.url.path.startswith("/api/"):
        token = extract_request_token(request.headers)
        if not verify_worker_auth_token(token):
            return JSONResponse(
                status_code=401,
                content={"detail": {"message": "Authentification invalide ou expirée pour le moteur de traduction."}},
            )
    return await call_next(request)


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


class EphemeralDecodedImageCache:
    """Byte-bounded RAM cache of decoded/resized read-only RGB arrays between Pass 1 (scan) and Pass 3 (render)."""

    def __init__(self, max_bytes: int = 0, ttl_seconds: int = 120):
        self.max_bytes = max(0, int(max_bytes))
        self.ttl_seconds = ttl_seconds
        self._store: "OrderedDict[str, tuple[float, Any, bool, int]]" = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.Lock()

    def get(self, key: Optional[str]):
        if not key or self.max_bytes <= 0:
            return None
        with self._lock:
            item = self._store.get(key)
            if not item:
                return None
            expires_at, arr, was_resized, nbytes = item
            if time.time() > expires_at:
                self._store.pop(key, None)
                self._total_bytes -= nbytes
                return None
            self._store.move_to_end(key)
            return arr, was_resized

    def set(self, key: Optional[str], arr, was_resized: bool) -> None:
        if not key or self.max_bytes <= 0:
            return
        nbytes = int(getattr(arr, "nbytes", 0))
        if nbytes <= 0 or nbytes > (self.max_bytes * 2) // 3:
            return
        arr.flags.writeable = False
        with self._lock:
            old = self._store.pop(key, None)
            if old:
                self._total_bytes -= old[3]
            self._store[key] = (time.time() + self.ttl_seconds, arr, was_resized, nbytes)
            self._total_bytes += nbytes
            while self._total_bytes > self.max_bytes and self._store:
                _, evicted_entry = self._store.popitem(last=False)
                self._total_bytes -= evicted_entry[3]


page_cache = EphemeralPageCache(max_items=PAGE_CACHE_ITEMS, ttl_seconds=300)
raw_image_cache = EphemeralBytesCache(max_bytes=RAW_IMAGE_CACHE_BYTES, ttl_seconds=300)
decoded_image_cache = EphemeralDecodedImageCache(max_bytes=DECODED_IMAGE_CACHE_BYTES, ttl_seconds=120)
shared_json_cache = SharedJsonTranslationCache()
# Async semaphore prevents zombie requests (from disconnected mobile/browser clients or Retraduire)
# from piling up inside threadpool threads and blocking the VPS for 5-10 minutes!
_INFERENCE_SEMAPHORE = threading.Semaphore(INFERENCE_CONCURRENCY)
_ASYNC_SEM_LOCK = threading.Lock()
_ASYNC_SEMS: Dict[int, asyncio.Semaphore] = {}


def _get_async_inference_sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    lid = id(loop)
    sem = _ASYNC_SEMS.get(lid)
    if sem is None:
        with _ASYNC_SEM_LOCK:
            sem = _ASYNC_SEMS.get(lid)
            if sem is None:
                sem = asyncio.Semaphore(INFERENCE_CONCURRENCY)
                _ASYNC_SEMS[lid] = sem
    return sem


async def _run_cancellable_inference(request: Request, fn, *args):
    """
    Acquire an inference slot ONLY while the HTTP client is still connected, and cancel mid-flight
    if the user refreshes, closes the tab, or taps 'Retraduire ce chapitre'!
    """
    if await request.is_disconnected():
        raise HTTPException(status_code=499, detail={"message": "Client disconnected before queue."})

    sem = _get_async_inference_sem()
    # Wait for semaphore while polling client disconnect every 0.25s so dead requests vanish immediately
    while True:
        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail={"message": "Client disconnected while queued."})
        try:
            await asyncio.wait_for(sem.acquire(), timeout=0.25)
            break
        except asyncio.TimeoutError:
            continue

    cancel_event = threading.Event()
    done_event = asyncio.Event()

    async def _watch_disconnect():
        while not done_event.is_set():
            try:
                if await request.is_disconnected():
                    cancel_event.set()
                    return
            except Exception:
                return
            try:
                await asyncio.wait_for(done_event.wait(), timeout=0.35)
            except asyncio.TimeoutError:
                pass

    watcher = asyncio.create_task(_watch_disconnect())
    try:
        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail={"message": "Client disconnected at start."})
        return await asyncio.to_thread(fn, *args, cancel_event)
    except InterruptedError:
        logger.info("Aborted in-flight inference promptly after client disconnect.")
        raise HTTPException(status_code=499, detail={"message": "Request aborted by client."})
    finally:
        done_event.set()
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        sem.release()


class ExtractRequest(BaseModel):
    url: str


class SourceChaptersRequest(BaseModel):
    series_url: str = ""
    source_series_id: str = ""


class SourcePagesRequest(BaseModel):
    chapter_url: str


class SourceKnownAnilistRequest(BaseModel):
    anilist_ids: List[int] = []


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
    omit_duplicate_original: bool = False
    bubbles: List[Dict[str, Any]] = []


def _decode_cached(raw_bytes: bytes, image_key: Optional[str] = None):
    if image_key:
        hit = decoded_image_cache.get(image_key)
        if hit is not None:
            return hit
    img_rgb, was_resized = decode_image_bytes(raw_bytes)
    if image_key:
        decoded_image_cache.set(image_key, img_rgb, was_resized)
    return img_rgb, was_resized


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
        "bubble_shape": b.bubble_shape,
        "tone": b.tone,
        "bg_mode": b.bg_mode,
        "angle_deg": b.angle_deg,
        "shadow_color": b.shadow_color,
        "gradient_bottom_color": b.gradient_bottom_color,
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
        "bubble_shape": b.bubble_shape,
        "tone": b.tone,
        "bg_mode": b.bg_mode,
        "angle_deg": round(float(b.angle_deg), 1),
        "shadow_color": b.shadow_color,
        "gradient_bottom_color": b.gradient_bottom_color,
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
        "full_bubble_box": [int(v) for v in b.full_bubble_box] if b.full_bubble_box else None,
        "is_partitioned_lobe": bool(b.is_partitioned_lobe),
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
    fb = d.get("full_bubble_box")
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
        bubble_shape=str(d.get("bubble_shape") or "round"),
        tone=str(d.get("tone") or "dialogue"),
        bg_mode=str(d.get("bg_mode") or ("complex" if d.get("is_complex_bg") else "solid")),
        angle_deg=float(d.get("angle_deg") or 0.0),
        shadow_color=d.get("shadow_color"),
        gradient_bottom_color=d.get("gradient_bottom_color"),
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
        full_bubble_box=(int(fb[0]), int(fb[1]), int(fb[2]), int(fb[3])) if fb and len(fb) == 4 else None,
        is_partitioned_lobe=bool(d.get("is_partitioned_lobe", False)),
        parent_text_box=(int(pt[0]), int(pt[1]), int(pt[2]), int(pt[3])) if pt and len(pt) == 4 else None,
        lines=lines,
    )


_LIBC = None
if os.name == "posix":
    try:
        _LIBC = ctypes.CDLL("libc.so.6")
    except Exception:
        _LIBC = None


def _trim_process_memory() -> None:
    """Release freed OpenCV/ONNX/PIL buffers back to Linux OS (prevents glibc arena hoarding on 2 GB VPS!)."""
    if IS_LOW_MEM:
        gc.collect()
        if _LIBC is not None:
            try:
                _LIBC.malloc_trim(0)
            except Exception:
                pass


def _scan_page_bytes(
    raw_bytes: bytes,
    source_lang: str = "auto",
    chapter_title: Optional[str] = None,
    skip_free_text: bool = False,
    image_key: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Pass 1: Detect bubbles, run OCR, extract visual styles & filter noise — returns compact JSON (no image)."""
    t0 = time.perf_counter()
    with _INFERENCE_SEMAPHORE:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected")
        img_rgb, _ = _decode_cached(raw_bytes, image_key)
        img_h, img_w = img_rgb.shape[:2]

        comic_regions = detect_comic_regions(img_rgb, cancel_event=cancel_event)
        if comic_regions is not None:
            ocr_lines = detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint=source_lang, cancel_event=cancel_event)
        else:
            ocr_lines = detect_ocr_lines(img_rgb, lang_hint=source_lang, cancel_event=cancel_event)

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected")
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
        _trim_process_memory()

    logger.info("scan-page done in %.2fs (%dx%d, bubbles=%d)", time.perf_counter() - t0, img_w, img_h, len(scan_bubbles))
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
    image_key: Optional[str] = None,
    omit_duplicate_original: bool = False,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Pass 3: Erase VO & typeset pre-translated bubbles onto the page without re-running RT-DETR or OCR."""
    t0 = time.perf_counter()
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
                "original_image": "" if omit_duplicate_original else orig_uri,
                "translated_image": orig_uri,
            }

    with _INFERENCE_SEMAPHORE:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected")
        img_rgb, _ = _decode_cached(raw_bytes, image_key)
        img_h, img_w = img_rgb.shape[:2]

        cleaned_rgb = clean_bubbles_inpaint(img_rgb, bubbles) if bubbles else img_rgb
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected")
        typeset_rgb = render_translated_bubbles_onto_image(cleaned_rgb, bubbles, target_lang=target_lang) if bubbles else cleaned_rgb

        serialized_bubbles = [_serialize_bubble_for_client(b, img_w, img_h) for b in bubbles]
        # Reuse raw downloaded bytes directly for VO toggle (0ms re-encode even when width > 1120px; CSS scales width 100%)
        raw_uri = raw_bytes_to_data_uri(raw_bytes)
        if not serialized_bubbles:
            translated_uri = raw_uri or encode_image_data_uri(img_rgb, quality=86)
            orig_uri = "" if omit_duplicate_original else translated_uri
        else:
            orig_uri = raw_uri or encode_image_data_uri(img_rgb, quality=86)
            translated_uri = encode_image_data_uri(typeset_rgb, quality=86)

        del img_rgb, cleaned_rgb, typeset_rgb
        _trim_process_memory()

    logger.info("render-page done in %.2fs (%dx%d, bubbles=%d)", time.perf_counter() - t0, img_w, img_h, len(serialized_bubbles))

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
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Run full manga pipeline on a single page purely in RAM."""
    digest = hashlib.sha256(raw_bytes).hexdigest()
    title_key = hashlib.md5((chapter_title or "").encode("utf-8")).hexdigest()[:8]
    cache_key = f"{digest}:{source_lang}:{target_lang}:{title_key}:{int(skip_free_text)}"
    cached = page_cache.get(cache_key)
    if cached is not None:
        return cached

    with _INFERENCE_SEMAPHORE:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected")
        img_rgb, was_resized = decode_image_bytes(raw_bytes)
        img_h, img_w = img_rgb.shape[:2]

        # 1. Dedicated manga/webtoon bubble + free-text detector (RT-DETR ONNX)
        comic_regions = detect_comic_regions(img_rgb, cancel_event=cancel_event)

        # 2. Native-resolution OCR directly on RT-DETR bubble crops + empty dark-panel narration fallback
        if comic_regions is not None:
            ocr_lines = detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint=source_lang, cancel_event=cancel_event)
        else:
            ocr_lines = detect_ocr_lines(img_rgb, lang_hint=source_lang, cancel_event=cancel_event)

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected")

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
        typeset_rgb = render_translated_bubbles_onto_image(cleaned_rgb, bubbles, target_lang=target_lang) if bubbles else cleaned_rgb

        serialized_bubbles = [_serialize_bubble_for_client(b, img_w, img_h) for b in bubbles]

        # Reuse original bytes directly (zero re-encoding cost!) whenever image wasn't resized
        orig_uri = (None if was_resized else raw_bytes_to_data_uri(raw_bytes)) or encode_image_data_uri(img_rgb, quality=86)
        translated_uri = orig_uri if not serialized_bubbles else encode_image_data_uri(typeset_rgb, quality=86)

        del img_rgb, cleaned_rgb, typeset_rgb
        _trim_process_memory()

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
        "auth_enabled": is_auth_required(),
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
        "series_title_hint": chapter.series_title_hint,
        "series_page_url": chapter.series_page_url,
        "pages_count": len(chapter.pages),
        "pages": [asdict(p) for p in chapter.pages],
    }


@app.post("/api/extract-series-meta")
async def api_extract_series_meta(req: ExtractRequest):
    try:
        return await asyncio.to_thread(extract_series_metadata_from_url, req.url)
    except ExtractionError as exc:
        raise HTTPException(
            status_code=422 if not exc.blocked else 403,
            detail={"message": str(exc), "blocked": exc.blocked},
        ) from exc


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
        # Run CPU-heavy ONNX pipeline off the main event loop & abort immediately if client disconnects!
        return await _run_cancellable_inference(
            request,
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
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Page translation error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors du traitement de la planche : {exc}"}) from exc


@app.post("/api/scan-page")
async def api_scan_page(req: ScanPageRequest, request: Request):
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

    if await request.is_disconnected():
        raise HTTPException(status_code=499, detail={"message": "Client disconnected."})

    try:
        raw_bytes = await asyncio.to_thread(_fetch_image_cached, req.image_url, req.referer)
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc

    try:
        res = await _run_cancellable_inference(
            request,
            _scan_page_bytes,
            raw_bytes,
            req.source_lang,
            req.chapter_title,
            req.skip_free_text,
            req.image_url,
        )
        res["cache_hit"] = False
        res["already_translated"] = False
        return res
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Page scan error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors de l'analyse de la planche : {exc}"}) from exc


@app.post("/api/translate-chapter")
async def api_translate_chapter(req: TranslateChapterRequest):
    """Pass 2: Translate ALL bubbles of a chapter in 1 contextual Groq LLM request (auto-fallback to Google Translate)."""
    try:
        styles_out: List[Optional[str]] = []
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
            styles_out,
        )
        return {
            "detected_lang": detected_lang,
            "target_lang": req.target_lang,
            "engine": engine,
            "translations": translations,
            "styles": styles_out if len(styles_out) == len(translations) else [None] * len(translations),
        }
    except Exception as exc:
        logger.exception("Chapter translation error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors de la traduction du chapitre : {exc}"}) from exc


@app.post("/api/render-page")
async def api_render_page(req: RenderPageRequest, request: Request):
    """Pass 3: Erase original text & render pre-translated bubbles onto the page without re-running OCR."""
    if await request.is_disconnected():
        raise HTTPException(status_code=499, detail={"message": "Client disconnected."})

    try:
        raw_bytes = await asyncio.to_thread(_fetch_image_cached, req.image_url, req.referer)
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc

    # Fast path for 0-bubble pages (banners, full-page splash art): skip inference semaphore completely!
    if not req.bubbles:
        orig_uri = raw_bytes_to_data_uri(raw_bytes)
        if orig_uri:
            if req.save_cache and req.image_url and req.target_lang:
                cache_entry = {"width": 0, "height": 0, "detected_lang": req.detected_lang, "bubbles_count": 0, "bubbles": []}
                shared_json_cache.set(req.image_url, req.source_lang, req.target_lang, req.skip_free_text, cache_entry)
                if req.source_lang != "auto":
                    shared_json_cache.set(req.image_url, "auto", req.target_lang, req.skip_free_text, cache_entry)
            return {
                "width": 0,
                "height": 0,
                "detected_lang": req.detected_lang,
                "target_lang": req.target_lang,
                "bubbles_count": 0,
                "rendered_on_image": True,
                "bubbles": [],
                "original_image": "" if req.omit_duplicate_original else orig_uri,
                "translated_image": orig_uri,
            }

    try:
        rendered = await _run_cancellable_inference(
            request,
            _render_page_bytes,
            raw_bytes,
            req.bubbles,
            req.target_lang,
            req.detected_lang,
            req.image_url,
            req.omit_duplicate_original,
        )
        # Persist ONLY compact bubble metadata + translated text (~1.5 KB compressed, ZERO image bytes!)
        # Guard: NEVER poison the 14-day shared cache with untranslated/empty bubbles!
        all_bubbles_translated = all(
            bool(str(b.get("translated_text") or "").strip())
            for b in req.bubbles
            if str(b.get("original_text") or "").strip()
        )
        if req.save_cache and req.image_url and req.target_lang and all_bubbles_translated:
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
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Page render error")
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors du rendu de la planche : {exc}"}) from exc


def _detect_image_mime(raw_bytes: bytes) -> str:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp" and b"avif" in raw_bytes[8:16]:
        return "image/avif"
    return "image/jpeg"


@app.get("/api/sources")
async def api_list_sources():
    """List all configured scan source connectors (AniVerse FR, Asura Scans EN, ...)."""
    return {
        "sources": [src.metadata() for src in list_sources()],
    }


@app.get("/api/sources/proxy-image")
async def api_proxy_source_image(
    url: str = Query(..., min_length=10, max_length=2000),
    referer: Optional[str] = Query(default=None, max_length=500),
):
    """
    Stream a scan page image directly from ephemeral RAM cache for direct FR reading (0 disk/DB storage).
    Strictly restricted to verified scan CDN hosts + anti-SSRF IP pinning.
    """
    if not is_allowed_proxy_image_url(url):
        raise HTTPException(
            status_code=403,
            detail={"message": "Domaine d'image non autorisé par le proxy MangaTrack."},
        )
    try:
        clean_url = validate_public_url(url)
        raw_bytes = await asyncio.to_thread(_fetch_image_cached, clean_url, referer)
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "blocked": exc.blocked}) from exc
    except Exception as exc:
        logger.exception("Proxy image error")
        raise HTTPException(status_code=502, detail={"message": f"Erreur lors du chargement de la planche : {exc}"}) from exc

    return Response(
        content=raw_bytes,
        media_type=_detect_image_mime(raw_bytes),
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/sources/{source_key}/latest")
async def api_source_latest(
    source_key: str,
    page: int = Query(default=1, ge=1, le=20),
    page_size: int = Query(default=24, ge=1, le=60),
):
    """Return latest chapter releases from a given scan source."""
    source = get_source(source_key)
    if source is None:
        raise HTTPException(status_code=404, detail={"message": f"Source inconnue : {source_key}"})
    try:
        items = await asyncio.to_thread(source.get_latest_updates, page, page_size)
        return {
            "source": source.metadata(),
            "page": page,
            "page_size": page_size,
            "items": [item.to_dict() for item in items],
        }
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "blocked": exc.blocked}) from exc
    except Exception as exc:
        logger.exception("Source latest error (%s)", source_key)
        raise HTTPException(status_code=500, detail={"message": f"Erreur sur la source {source.name} : {exc}"}) from exc


@app.get("/api/sources/{source_key}/search")
async def api_source_search(
    source_key: str,
    q: str = Query(default="", max_length=200),
    page: int = Query(default=1, ge=1, le=20),
    page_size: int = Query(default=24, ge=1, le=48),
):
    """Search series on a specific scan source."""
    source = get_source(source_key)
    if source is None:
        raise HTTPException(status_code=404, detail={"message": f"Source inconnue : {source_key}"})
    try:
        items = await asyncio.to_thread(source.search, q, page, page_size)
        return {
            "source": source.metadata(),
            "query": q,
            "page": page,
            "page_size": page_size,
            "items": [item.to_dict() for item in items],
        }
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "blocked": exc.blocked}) from exc
    except Exception as exc:
        logger.exception("Source search error (%s)", source_key)
        raise HTTPException(status_code=500, detail={"message": f"Erreur de recherche sur {source.name} : {exc}"}) from exc


@app.post("/api/sources/{source_key}/known-anilist")
async def api_source_known_anilist(source_key: str, req: SourceKnownAnilistRequest):
    """Batch-resolve MangaTrack AniList IDs against a source that supports native AniList mapping (e.g. AniVerse)."""
    source = get_source(source_key)
    if source is None:
        raise HTTPException(status_code=404, detail={"message": f"Source inconnue : {source_key}"})
    try:
        mapping = await asyncio.to_thread(source.resolve_known_anilist_ids, req.anilist_ids)
        return {
            "source": source.metadata(),
            "items": {str(k): v for k, v in mapping.items()},
        }
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "blocked": exc.blocked}) from exc
    except Exception as exc:
        logger.exception("Source known-anilist error (%s)", source_key)
        raise HTTPException(status_code=500, detail={"message": f"Erreur de correspondance AniList sur {source.name} : {exc}"}) from exc


@app.post("/api/sources/{source_key}/chapters")
async def api_source_chapters(source_key: str, req: SourceChaptersRequest):
    """Fetch complete chapter metadata list (numbers, URLs, release dates) for a series on a source."""
    source = get_source(source_key)
    if source is None:
        raise HTTPException(status_code=404, detail={"message": f"Source inconnue : {source_key}"})
    try:
        detail = await asyncio.to_thread(source.get_series_chapters, req.series_url, req.source_series_id)
        return {
            "source": source.metadata(),
            "series": detail.to_dict(),
        }
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "blocked": exc.blocked}) from exc
    except Exception as exc:
        logger.exception("Source chapters error (%s)", source_key)
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors du chargement des chapitres sur {source.name} : {exc}"}) from exc


@app.post("/api/sources/{source_key}/pages")
async def api_source_pages(source_key: str, req: SourcePagesRequest):
    """Resolve ordered page image URLs for a chapter at read time (never persisted)."""
    source = get_source(source_key)
    if source is None:
        raise HTTPException(status_code=404, detail={"message": f"Source inconnue : {source_key}"})
    try:
        chapter = await asyncio.to_thread(source.get_chapter_pages, req.chapter_url)
        return {
            "source": source.metadata(),
            "title": chapter.title,
            "source_url": chapter.source_url,
            "source_site": chapter.source_site,
            "referer": chapter.referer,
            "chapter_number": chapter.chapter_number,
            "pages_count": len(chapter.pages),
            "pages": [asdict(p) for p in chapter.pages],
            "next_chapter_url": chapter.next_chapter_url,
            "prev_chapter_url": chapter.prev_chapter_url,
            "series_title_hint": chapter.series_title_hint,
            "series_page_url": chapter.series_page_url,
        }
    except ExtractionError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "blocked": exc.blocked}) from exc
    except Exception as exc:
        logger.exception("Source pages error (%s)", source_key)
        raise HTTPException(status_code=500, detail={"message": f"Erreur lors du chargement des planches sur {source.name} : {exc}"}) from exc
