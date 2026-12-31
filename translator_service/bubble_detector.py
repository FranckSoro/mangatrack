"""
Manga/Webtoon Comic Text & Bubble Detector using ogkalu/comic-text-and-bubble-detector
(RT-DETR v2 INT8 ONNX, ~42 MB, runs fast on CPU via onnxruntime, zero PyTorch).

Detects 3 semantic classes trained specifically on real manga & webtoons:
- 'bubble'      (class 0): speech bubble contour
- 'text_bubble' (class 1): dialogue text inside a speech bubble
- 'text_free'   (class 2): floating text / title / SFX directly on artwork
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import cv2
import numpy as np
import requests

logger = logging.getLogger(__name__)

from .runtime_config import ONNX_INTER_THREADS, ONNX_INTRA_THREADS, ONNX_MEM_ARENA

DETECTOR_URL = "https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/detector_int8.onnx"
DEFAULT_DETECTOR_PATH = Path(__file__).resolve().parent / "models" / "comic_bubble_detector_int8.onnx"

LABEL_MAP = {
    0: "bubble",
    1: "text_bubble",
    2: "text_free",
}

_lock = threading.Lock()
_session = None
_load_failed = False


@dataclass
class ComicRegion:
    kind: str  # "bubble" | "text_bubble" | "text_free"
    x1: int
    y1: int
    x2: int
    y2: int
    score: float

    @property
    def w(self) -> int:
        return max(1, self.x2 - self.x1)

    @property
    def h(self) -> int:
        return max(1, self.y2 - self.y1)


def _ensure_detector_file() -> Optional[Path]:
    model_path = Path(os.getenv("BUBBLE_DETECTOR_PATH", str(DEFAULT_DETECTOR_PATH)))
    if model_path.exists() and model_path.stat().st_size > 10 * 1024 * 1024:
        return model_path

    if os.getenv("DISABLE_BUBBLE_DETECTOR", "").lower() in ("1", "true", "yes"):
        return None

    try:
        model_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = model_path.with_suffix(".onnx.part")
        logger.info("Downloading comic-text-and-bubble-detector ONNX to %s ...", model_path)
        with requests.get(DETECTOR_URL, stream=True, timeout=60, allow_redirects=True) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
        tmp_path.replace(model_path)
        return model_path
    except Exception as exc:
        logger.warning("Could not download comic bubble detector (%s).", exc)
        return None


def get_bubble_detector_session():
    global _session, _load_failed
    if _session is not None:
        return _session
    if _load_failed:
        return None

    with _lock:
        if _session is not None:
            return _session
        if _load_failed:
            return None

        model_path = _ensure_detector_file()
        if model_path is None:
            _load_failed = True
            return None

        try:
            import onnxruntime as ort

            available = ort.get_available_providers()
            providers = [p for p in ("CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider") if p in available]
            if not providers:
                providers = ["CPUExecutionProvider"]
            opts = ort.SessionOptions()
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            opts.enable_cpu_mem_arena = ONNX_MEM_ARENA
            opts.enable_mem_pattern = ONNX_MEM_ARENA
            opts.intra_op_num_threads = ONNX_INTRA_THREADS
            opts.inter_op_num_threads = ONNX_INTER_THREADS
            _session = ort.InferenceSession(str(model_path), sess_options=opts, providers=providers)
            logger.info("Comic bubble detector loaded with providers: %s", _session.get_providers())
            return _session
        except Exception as exc:
            logger.warning("Failed to initialize comic bubble detector (%s).", exc)
            _load_failed = True
            return None


def _iou(a: ComicRegion, b: ComicRegion) -> float:
    ix1 = max(a.x1, b.x1)
    iy1 = max(a.y1, b.y1)
    ix2 = min(a.x2, b.x2)
    iy2 = min(a.y2, b.y2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = a.w * a.h + b.w * b.h - inter
    return inter / max(1.0, float(union))


def _containment(a: ComicRegion, b: ComicRegion) -> float:
    """Fraction of the smaller box contained inside the larger box."""
    ix1 = max(a.x1, b.x1)
    iy1 = max(a.y1, b.y1)
    ix2 = min(a.x2, b.x2)
    iy2 = min(a.y2, b.y2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    min_area = min(a.w * a.h, b.w * b.h)
    return inter / max(1.0, float(min_area))


def _nms_regions(regions: List[ComicRegion], iou_thresh: float = 0.5, contain_thresh: float = 0.60) -> List[ComicRegion]:
    """
    Merge tile-split overlapping halves of the same bubble/text box (e.g. a 500px spiky bubble
    crossing y=4500 between two vertical tiles!) and suppress nested duplicate sub-boxes.
    """
    if len(regions) <= 1:
        return regions
    # Prefer higher confidence, and for near-ties prefer the fuller enclosing box
    ordered = sorted(regions, key=lambda r: (round(r.score, 2), r.w * r.h), reverse=True)
    kept: List[ComicRegion] = []
    for cand in ordered:
        merged = False
        for ex in kept:
            if cand.kind != ex.kind:
                continue
            iou = _iou(cand, ex)
            cont = _containment(cand, ex)
            # Check horizontal alignment + partial vertical overlap (typical of a tall bubble cut across a tile seam!)
            ix1 = max(cand.x1, ex.x1)
            ix2 = min(cand.x2, ex.x2)
            iy1 = max(cand.y1, ex.y1)
            iy2 = min(cand.y2, ex.y2)
            h_ov = max(0, ix2 - ix1) / max(1.0, float(min(cand.w, ex.w)))
            v_ov = max(0, iy2 - iy1) / max(1.0, float(min(cand.h, ex.h)))
            is_tile_split_same = (
                h_ov >= 0.65
                and v_ov >= 0.20
                and abs(cand.x1 - ex.x1) < 75
                and abs(cand.x2 - ex.x2) < 75
            )

            if iou > iou_thresh or cont > contain_thresh or is_tile_split_same:
                # Union overlapping halves OR expand when a larger enclosing box absorbs a higher-scored sub-line
                if is_tile_split_same or iou > iou_thresh or (cand.w * cand.h > ex.w * ex.h and cont > 0.80):
                    ex.x1 = min(ex.x1, cand.x1)
                    ex.y1 = min(ex.y1, cand.y1)
                    ex.x2 = max(ex.x2, cand.x2)
                    ex.y2 = max(ex.y2, cand.y2)
                    ex.score = max(ex.score, cand.score)
                merged = True
                break
        if not merged:
            kept.append(cand)

    # Second pass: prune sub-boxes stranded inside an expanded same-kind parent box,
    # and drop low-score `text_free` duplicates already covered by a `text_bubble`.
    if len(kept) > 1:
        pruned: List[ComicRegion] = []
        kept_by_area = sorted(kept, key=lambda r: (0 if r.kind == "text_bubble" else 1, -(r.w * r.h), -r.score))
        for cand in kept_by_area:
            redundant = False
            cand_area = max(1, cand.w * cand.h)
            for ex in pruned:
                ix1, iy1 = max(cand.x1, ex.x1), max(cand.y1, ex.y1)
                ix2, iy2 = min(cand.x2, ex.x2), min(cand.y2, ex.y2)
                if ix2 <= ix1 or iy2 <= iy1:
                    continue
                cov = ((ix2 - ix1) * (iy2 - iy1)) / float(cand_area)
                if cand.kind == ex.kind and cov >= 0.85:
                    ex.score = max(ex.score, cand.score)
                    redundant = True
                    break
                if cand.kind == "text_free" and ex.kind == "text_bubble" and cov >= 0.75:
                    redundant = True
                    break
            if not redundant:
                pruned.append(cand)
        kept = pruned

    return kept


def _detect_tile(
    session,
    tile_rgb: np.ndarray,
    y_offset: int,
    full_w: int,
    full_h: int,
    score_thresh: float,
    has_top_cut: bool = False,
    has_bottom_cut: bool = False,
) -> List[ComicRegion]:
    th, tw = tile_rgb.shape[:2]
    inp = cv2.dnn.blobFromImage(tile_rgb, 1.0 / 255.0, (640, 640), swapRB=False, crop=False)
    sizes = np.array([[tw, th]], dtype=np.int64)

    labels, boxes, scores = session.run(None, {"images": inp, "orig_target_sizes": sizes})
    out: List[ComicRegion] = []
    for lbl, box, sc in zip(labels[0], boxes[0], scores[0]):
        score = float(sc)
        kind = LABEL_MAP.get(int(lbl))
        if not kind:
            continue
        # Use a lower threshold for floating dark-panel narration ('text_free') so full-width dramatic
        # narrations over dark backgrounds are never skipped!
        min_sc = 0.26 if kind == "text_free" else score_thresh
        if score < min_sc:
            continue
        ly1 = float(box[1])
        ly2 = float(box[3])
        # Skip boxes clipped right against an internal vertical tile cut (the overlapping neighbor tile sees them whole!)
        if has_top_cut and ly1 <= 8.0 and (ly2 - ly1) < 260:
            continue
        if has_bottom_cut and ly2 >= th - 8.0 and (ly2 - ly1) < 260:
            continue
        x1 = max(0, min(full_w, int(round(float(box[0])))))
        y1 = max(0, min(full_h, int(round(ly1)) + y_offset))
        x2 = max(0, min(full_w, int(round(float(box[2])))))
        y2 = max(0, min(full_h, int(round(ly2)) + y_offset))
        if x2 > x1 + 6 and y2 > y1 + 6:
            out.append(ComicRegion(kind=kind, x1=x1, y1=y1, x2=x2, y2=y2, score=score))
    return out


def detect_comic_regions(
    img_rgb: np.ndarray,
    score_thresh: float = 0.42,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[List[ComicRegion]]:
    """
    Detect comic speech bubbles and text zones across a manga page or tall webtoon strip.
    Returns None if the detector model is unavailable.
    """
    session = get_bubble_detector_session()
    if session is None:
        return None

    img_h, img_w = img_rgb.shape[:2]
    # Balance small-bubble accuracy & VPS CPU speed: pages up to 2850px tall (e.g. 1120x2650 resized
    # manga/webtoon strips) run in 1 pass instead of 2; taller strips use 2500px overlapping tiles.
    if img_h <= 2850:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected during bubble detection")
        return _nms_regions(_detect_tile(session, img_rgb, 0, img_w, img_h, score_thresh))

    tile_h = 2500
    overlap = 260
    step = tile_h - overlap
    all_regions: List[ComicRegion] = []

    y = 0
    while y < img_h:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected during bubble detection")
        # If the remaining tail beyond this tile is tiny (<220px), shift this final full-height tile
        # to end at img_h — avoids an extra 1.2s RT-DETR pass on a vertically stretched sliver!
        if y > 0 and (img_h - (y + tile_h)) > 0 and (img_h - (y + tile_h)) < 220:
            y = max(0, img_h - tile_h)
        y2 = min(img_h, y + tile_h)
        tile = img_rgb[y:y2, :]
        # Skip completely blank/solid spacer tiles (common in webtoons) for free speedup
        if float(np.std(tile[::16, ::16])) >= 4.0:
            all_regions.extend(
                _detect_tile(
                    session,
                    tile,
                    y,
                    img_w,
                    img_h,
                    score_thresh,
                    has_top_cut=(y > 0),
                    has_bottom_cut=(y2 < img_h),
                )
            )
        if y2 >= img_h:
            break
        y += step

    return _nms_regions(all_regions)
