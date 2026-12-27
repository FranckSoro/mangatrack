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
            opts.enable_cpu_mem_arena = False
            opts.enable_mem_pattern = False
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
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
    """Suppress both duplicate IoU boxes AND nested sub-boxes inside the same speech bubble."""
    if len(regions) <= 1:
        return regions
    # Prefer higher confidence, and for near-ties prefer the fuller enclosing box
    ordered = sorted(regions, key=lambda r: (round(r.score, 2), r.w * r.h), reverse=True)
    kept: List[ComicRegion] = []
    for cand in ordered:
        if any(
            cand.kind == ex.kind and (_iou(cand, ex) > iou_thresh or _containment(cand, ex) > contain_thresh)
            for ex in kept
        ):
            continue
        kept.append(cand)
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
    resized = cv2.resize(tile_rgb, (640, 640), interpolation=cv2.INTER_LINEAR)
    inp = np.transpose(resized.astype(np.float32) / 255.0, (2, 0, 1))[None, ...]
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
        if has_top_cut and ly1 <= 6.0 and (ly2 - ly1) < 220:
            continue
        if has_bottom_cut and ly2 >= th - 6.0 and (ly2 - ly1) < 220:
            continue
        x1 = max(0, min(full_w, int(round(float(box[0])))))
        y1 = max(0, min(full_h, int(round(ly1)) + y_offset))
        x2 = max(0, min(full_w, int(round(float(box[2])))))
        y2 = max(0, min(full_h, int(round(ly2)) + y_offset))
        if x2 > x1 + 6 and y2 > y1 + 6:
            out.append(ComicRegion(kind=kind, x1=x1, y1=y1, x2=x2, y2=y2, score=score))
    return out


def detect_comic_regions(img_rgb: np.ndarray, score_thresh: float = 0.42) -> Optional[List[ComicRegion]]:
    """
    Detect comic speech bubbles and text zones across a manga page or tall webtoon strip.
    Returns None if the detector model is unavailable.
    """
    session = get_bubble_detector_session()
    if session is None:
        return None

    img_h, img_w = img_rgb.shape[:2]
    if img_h <= 2000:
        return _nms_regions(_detect_tile(session, img_rgb, 0, img_w, img_h, score_thresh))

    tile_h = 1800
    overlap = 300
    step = tile_h - overlap
    all_regions: List[ComicRegion] = []

    y = 0
    while y < img_h:
        y2 = min(img_h, y + tile_h)
        tile = img_rgb[y:y2, :]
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
