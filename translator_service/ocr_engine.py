"""
Open-source CPU-friendly OCR engine using RapidOCR (ONNX PaddleOCR) with:
- Automatic overlapping vertical tiling for tall Webtoon/Manhwa strips (up to 20,000+ px tall!)
- High-resolution detection (Det.limit_side_len=1280)
- Boundary-clip filtering + IoU deduplication across overlapping tiles
- Noise/gibberish filtering so artwork is never mistakenly erased
"""
from __future__ import annotations

import logging
import math
import re
import threading
from typing import Dict, List, Optional

import cv2
import numpy as np

from .runtime_config import ONNX_INTER_THREADS, ONNX_INTRA_THREADS, ONNX_MEM_ARENA
from .style_and_inpaint import OCRLine

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_engines: Dict[str, object] = {}


def _build_rapidocr_engine(lang_hint: str = "auto"):
    """
    Instantiate RapidOCR with high-res detection and fast/accurate recognition:
    - Uses RapidOCR's default PP-OCRv6 recognizer for English/Chinese/auto (~2.6x faster on CPU
      and higher confidence than legacy PP-OCRv4 mobile!) with `rec_batch_num=1` to eliminate
      aspect-ratio zero-padding waste across mixed-width dialogue lines.
    - Uses dedicated PP-OCRv4 mobile models for Korean, Japanese Kana, and accented Latin sources.
    """
    from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

    lang_map = {
        "ko": (LangRec.KOREAN, OCRVersion.PPOCRV4, ModelType.MOBILE),
        "ja": (LangRec.JAPAN, OCRVersion.PPOCRV4, ModelType.MOBILE),
        "latin": (LangRec.LATIN, OCRVersion.PPOCRV4, ModelType.MOBILE),
    }

    params: dict = {
        "Global.use_cls": False,  # Manga/webtoon dialogue is never upside-down 180°; disabling cls prevents flipping jagged fonts like "WH-WHAT?!" into "ie1VHM-HM"!
        # Use limit_type="max" so individual speech bubble crops (200-550px) stay at crisp native resolution
        # instead of being upscaled 4x-10x to 960px on their short side (~3x-6x faster & far lower RAM!).
        "Det.limit_type": "max",
        "Det.limit_side_len": 960,
        "Det.box_thresh": 0.50,
        # Avoid zero-padding short words ("NO!") to the width of wide narration lines on CPU
        "Rec.rec_batch_num": 1,
        "EngineConfig.onnxruntime.intra_op_num_threads": ONNX_INTRA_THREADS,
        "EngineConfig.onnxruntime.inter_op_num_threads": ONNX_INTER_THREADS,
        "EngineConfig.onnxruntime.enable_cpu_mem_arena": ONNX_MEM_ARENA,
    }
    entry = lang_map.get(lang_hint)
    if entry is not None:
        rec_lang, rec_ver, rec_model = entry
        params["Rec.lang_type"] = rec_lang
        params["Rec.ocr_version"] = rec_ver
        params["Rec.model_type"] = rec_model
        try:
            return RapidOCR(params=params)
        except Exception as exc:
            logger.warning("RapidOCR specific lang %s (%s) init failed (%s); using default.", lang_hint, rec_ver, exc)
            params.pop("Rec.lang_type", None)
            params.pop("Rec.ocr_version", None)
            params.pop("Rec.model_type", None)

    return RapidOCR(params=params)


def get_ocr_engine(lang_hint: str = "auto"):
    """Thread-safe lazy singleton cache of RapidOCR engines."""
    if lang_hint in ("ko", "ja"):
        key = lang_hint
    elif lang_hint in ("fr", "es", "de", "it", "pt", "latin"):
        key = "latin"
    else:
        # "auto", "en", "zh", "zh-CN", "default" all share the fast pre-warmed PP-OCRv6 engine
        key = "default"
    if key in _engines:
        return _engines[key]
    with _lock:
        if key not in _engines:
            _engines[key] = _build_rapidocr_engine(key)
        return _engines[key]


def _is_likely_noise(text: str, conf: float) -> bool:
    """Reject stray OCR artifacts on artwork (swords, hatching, hair) so we never smudge art."""
    t = text.strip()
    if not t:
        return True
    # Single non-alphanumeric or isolated tiny symbol
    if len(t) == 1:
        if not t.isalnum() and t not in ("?", "!"):
            return True
        if t.isascii() and t.isalpha() and t.upper() not in ("I", "A") and conf < 0.92:
            return True
    # Pure punctuation / dashes
    if re.fullmatch(r"[\W_]+", t) and not re.fullmatch(r"[!?….\-]+", t):
        return True
    # Pure numbers or tiny alphanumeric noise like "0", "10", "X4"
    if re.fullmatch(r"[0-9]+", t) or re.fullmatch(r"[A-Za-z][0-9]", t):
        return True
    # Skip URLs / scanlation credit domains so we don't mangle Discord/site footers
    if re.search(r"(discord\.gg/|https?://|\.(com|net|org|io|gg)\b)", t, re.IGNORECASE):
        return True
    # Very low confidence short gibberish
    if conf < 0.52 and len(t) <= 3:
        return True
    # High ratio of weird non-word symbols mixed with digits (typical hatching false positive)
    alnum = sum(1 for c in t if c.isalnum())
    if len(t) >= 4 and (alnum / len(t)) < 0.45 and conf < 0.85:
        return True
    return False


def _boxes_overlap_same_line(a: OCRLine, b: OCRLine) -> bool:
    """Check if two detections from adjacent overlapping tiles represent the same text line."""
    ix1 = max(a.x, b.x)
    iy1 = max(a.y, b.y)
    ix2 = min(a.x + a.w, b.x + b.w)
    iy2 = min(a.y + a.h, b.y + b.h)
    if ix2 <= ix1 or iy2 <= iy1:
        return False

    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1, a.w * a.h)
    area_b = max(1, b.w * b.h)
    min_area = min(area_a, area_b)
    if inter / min_area > 0.45:
        return True

    # Also catch same-line detections where one tile clipped part of a word
    cy_a = a.y + a.h / 2.0
    cy_b = b.y + b.h / 2.0
    if abs(cy_a - cy_b) < min(a.h, b.h) * 0.55 and (ix2 - ix1) > min(a.w, b.w) * 0.35:
        return True
    return False


def _deduplicate_lines(lines: List[OCRLine]) -> List[OCRLine]:
    """Keep the highest-confidence detection among overlapping duplicates from tile overlaps."""
    if len(lines) <= 1:
        return lines
    # Prefer higher confidence, then longer text
    ordered = sorted(lines, key=lambda l: (l.confidence, len(l.text)), reverse=True)
    kept: List[OCRLine] = []
    for cand in ordered:
        if any(_boxes_overlap_same_line(cand, existing) for existing in kept):
            continue
        kept.append(cand)
    return kept


def _run_ocr_on_tile(
    engine,
    tile_rgb: np.ndarray,
    y_offset: int,
    full_w: int,
    full_h: int,
    has_top_cut: bool,
    has_bottom_cut: bool,
    min_confidence: float,
) -> List[OCRLine]:
    tile_h = tile_rgb.shape[0]
    result = engine(tile_rgb)
    if result is None:
        return []

    boxes = getattr(result, "boxes", None)
    txts = getattr(result, "txts", None)
    scores = getattr(result, "scores", None)

    if boxes is None and isinstance(result, tuple):
        raw_items = result[0] or []
        boxes = [item[0] for item in raw_items]
        txts = [item[1] for item in raw_items]
        scores = [float(item[2]) for item in raw_items]

    if boxes is None or txts is None or len(txts) == 0:
        return []

    edge_margin = 10
    tile_lines: List[OCRLine] = []

    for box, txt, score in zip(boxes, txts, scores or [1.0] * len(txts)):
        text = str(txt).strip()
        conf = float(score) if score is not None else 1.0
        if conf < min_confidence or _is_likely_noise(text, conf):
            continue

        pts_local = [[float(p[0]), float(p[1])] for p in box]
        ys_local = [p[1] for p in pts_local]

        # Skip text clipped right on an internal tile cut; the overlapping neighbor tile sees it intact!
        if has_top_cut and min(ys_local) <= edge_margin:
            continue
        if has_bottom_cut and max(ys_local) >= tile_h - edge_margin:
            continue

        pts_global = [[p[0], p[1] + y_offset] for p in pts_local]
        xs = [p[0] for p in pts_global]
        ys = [p[1] for p in pts_global]
        x1 = max(0, int(math.floor(min(xs))))
        y1 = max(0, int(math.floor(min(ys))))
        x2 = min(full_w, int(math.ceil(max(xs))))
        y2 = min(full_h, int(math.ceil(max(ys))))
        w = max(1, x2 - x1)
        h = max(1, y2 - y1)

        is_vertical = (h > w * 1.8) and (len(text) >= 2)
        tile_lines.append(
            OCRLine(
                text=text,
                confidence=conf,
                polygon=pts_global,
                x=x1,
                y=y1,
                w=w,
                h=h,
                is_vertical=is_vertical,
            )
        )

    return tile_lines


def detect_ocr_lines_in_regions(
    img_rgb: np.ndarray,
    comic_regions: list,
    lang_hint: str = "auto",
    min_confidence: float = 0.45,
    cancel_event: Optional[threading.Event] = None,
) -> List[OCRLine]:
    """
    Fast, native-resolution OCR strictly on RT-DETR detected comic text/bubble crops:
    - 5-8x faster on tall 16,000px webtoons (skips empty artwork tiles!)
    - Full native pixel resolution inside every speech bubble (catches jagged fonts like "WH-WHAT?!")
    - Zero tile-boundary cuts through speech bubbles!
    """
    if not comic_regions:
        return []

    engine = get_ocr_engine(lang_hint)
    img_h, img_w = img_rgb.shape[:2]

    # Prefer tight text_bubble + text_free regions; also include any standalone bubble that has no text_bubble inside it
    text_bubbles = [r for r in comic_regions if r.kind == "text_bubble"]
    free_texts = [r for r in comic_regions if r.kind == "text_free"]
    standalone_bubbles = []
    for b in comic_regions:
        if b.kind != "bubble":
            continue
        has_inner = any(
            (min(b.x2, tb.x2) > max(b.x1, tb.x1)) and (min(b.y2, tb.y2) > max(b.y1, tb.y1))
            for tb in text_bubbles
        )
        if not has_inner:
            standalone_bubbles.append(b)

    targets = text_bubbles + standalone_bubbles + free_texts
    all_lines: List[OCRLine] = []

    # Pre-index enclosing outer `bubble` boxes so if a `text_bubble` misses a stylized/emphasized
    # bottom line (like brush-painted "MANA." inside the same round speech bubble!), we expand
    # the OCR crop safely into the enclosing bubble interior (10% inset keeps the dark border outside).
    outer_bubbles = [r for r in comic_regions if r.kind == "bubble"]

    # Build expanded crop specifications first and deduplicate contained/near-identical rectangles
    # so two overlapping detections inside the same outer bubble never run OCR twice!
    raw_crop_specs: List[tuple[int, int, int, int, str]] = []
    for reg in targets:
        if reg.kind == "text_bubble":
            pad_x = max(14, min(42, int((reg.x2 - reg.x1) * 0.08)))
            pad_y = max(10, min(22, int((reg.y2 - reg.y1) * 0.06)))
            cx1 = max(0, reg.x1 - pad_x)
            cy1 = max(0, reg.y1 - pad_y)
            cx2 = min(img_w, reg.x2 + pad_x)
            cy2 = min(img_h, reg.y2 + pad_y)
            rcx = (reg.x1 + reg.x2) // 2
            rcy = (reg.y1 + reg.y2) // 2
            containing_obs = [
                ob for ob in outer_bubbles
                if ob.x1 <= rcx <= ob.x2 and ob.y1 <= rcy <= ob.y2
            ]
            if containing_obs:
                ob = min(containing_obs, key=lambda b: b.w * b.h)
                inset_x = max(12, int(ob.w * 0.10))
                inset_y = max(12, int(ob.h * 0.10))
                if (ob.y2 - reg.y2) > 36:
                    cy2 = max(cy2, min(img_h, ob.y2 - inset_y))
                if (reg.y1 - ob.y1) > 36:
                    cy1 = min(cy1, max(0, ob.y1 + inset_y))
                if (reg.x1 - ob.x1) > 32:
                    cx1 = min(cx1, max(0, ob.x1 + inset_x))
                if (ob.x2 - reg.x2) > 32:
                    cx2 = max(cx2, min(img_w, ob.x2 - inset_x))
        else:
            pad_x, pad_y = 14, 14
            cx1 = max(0, reg.x1 - pad_x)
            cy1 = max(0, reg.y1 - pad_y)
            cx2 = min(img_w, reg.x2 + pad_x)
            cy2 = min(img_h, reg.y2 + pad_y)

        if cx2 <= cx1 + 8 or cy2 <= cy1 + 8:
            continue
        crop_w = cx2 - cx1
        crop_h = cy2 - cy1
        if reg.kind == "text_free" and (crop_w < 70 or crop_h > crop_w * 6):
            continue
        if min(crop_w, crop_h) < 28:
            continue
        raw_crop_specs.append((cx1, cy1, cx2, cy2, reg.kind))

    # Sort larger/bubble crops first so redundant nested sub-crops are skipped cleanly
    raw_crop_specs.sort(key=lambda s: (0 if s[4] != "text_free" else 1, -((s[2] - s[0]) * (s[3] - s[1]))))
    crop_specs: List[tuple[int, int, int, int, str]] = []
    for spec in raw_crop_specs:
        sx1, sy1, sx2, sy2, skind = spec
        s_area = float(max(1, (sx2 - sx1) * (sy2 - sy1)))
        already_covered = False
        for kx1, ky1, kx2, ky2, _ in crop_specs:
            ix1, iy1 = max(sx1, kx1), max(sy1, ky1)
            ix2, iy2 = min(sx2, kx2), min(sy2, ky2)
            if ix2 > ix1 and iy2 > iy1 and (((ix2 - ix1) * (iy2 - iy1)) / s_area) >= 0.88:
                already_covered = True
                break
        if not already_covered:
            crop_specs.append((sx1, sy1, sx2, sy2, skind))

    for cx1, cy1, cx2, cy2, reg_kind in crop_specs:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected during OCR")

        crop = img_rgb[cy1:cy2, cx1:cx2]
        # Add a clean constant-color border (never BORDER_REPLICATE, which smears edge letters into stripes!)
        border = 24 if reg_kind == "text_bubble" else 16
        if border > 0:
            edge_px = np.concatenate([crop[0, :], crop[-1, :], crop[:, 0], crop[:, -1]], axis=0)
            fill_val = tuple(int(v) for v in np.median(edge_px, axis=0))
            crop = cv2.copyMakeBorder(crop, border, border, border, border, cv2.BORDER_CONSTANT, value=fill_val)

        # Hard safety net: even a legitimate but extremely elongated crop must never be upscaled
        # into a gigantic canvas. Pad the narrow side with the border color so aspect ratio <= 5.
        ch_, cw_ = crop.shape[:2]
        if max(ch_, cw_) > 5 * min(ch_, cw_):
            edge_px2 = np.concatenate([crop[0, :], crop[-1, :], crop[:, 0], crop[:, -1]], axis=0)
            fill2 = tuple(int(v) for v in np.median(edge_px2, axis=0))
            if ch_ > cw_:
                need = (ch_ // 5) - cw_
                left = need // 2
                crop = cv2.copyMakeBorder(crop, 0, 0, left, need - left, cv2.BORDER_CONSTANT, value=fill2)
                pad_left = left
            else:
                need = (cw_ // 5) - ch_
                top = need // 2
                crop = cv2.copyMakeBorder(crop, top, need - top, 0, 0, cv2.BORDER_CONSTANT, value=fill2)
                pad_left = 0
            extra_off_x, extra_off_y = (pad_left, 0) if ch_ > cw_ else (0, top)
        else:
            extra_off_x, extra_off_y = 0, 0

        result = engine(crop)
        if result is None:
            continue

        boxes = getattr(result, "boxes", None)
        txts = getattr(result, "txts", None)
        scores = getattr(result, "scores", None)
        if boxes is None and isinstance(result, tuple):
            raw_items = result[0] or []
            boxes = [item[0] for item in raw_items]
            txts = [item[1] for item in raw_items]
            scores = [float(item[2]) for item in raw_items]

        if boxes is None or txts is None or len(txts) == 0:
            continue

        # Confirmed speech bubbles can safely accept slightly lower conf (0.45) to catch stylized shouts
        local_min_conf = min_confidence if reg_kind != "text_free" else max(0.62, min_confidence)

        for box, txt, score in zip(boxes, txts, scores or [1.0] * len(txts)):
            text = str(txt).strip()
            conf = float(score) if score is not None else 1.0
            if conf < local_min_conf or _is_likely_noise(text, conf):
                continue

            pts_global = [
                [float(p[0]) - border - extra_off_x + cx1, float(p[1]) - border - extra_off_y + cy1]
                for p in box
            ]
            xs = [p[0] for p in pts_global]
            ys = [p[1] for p in pts_global]
            x1 = max(0, int(math.floor(min(xs))))
            y1 = max(0, int(math.floor(min(ys))))
            x2 = min(img_w, int(math.ceil(max(xs))))
            y2 = min(img_h, int(math.ceil(max(ys))))
            w = max(1, x2 - x1)
            h = max(1, y2 - y1)

            is_vertical = (h > w * 1.8) and (len(text) >= 2)
            all_lines.append(
                OCRLine(
                    text=text,
                    confidence=conf,
                    polygon=pts_global,
                    x=x1,
                    y=y1,
                    w=w,
                    h=h,
                    is_vertical=is_vertical,
                )
            )

    # Safety pass for full-width dramatic narration text on dark/black panels that RT-DETR
    # occasionally misses (e.g. "IS SUFFERING FROM THE DARKNESS...", "REALLY STAY BY HER SIDE?"):
    # Only scan vertical bands that contain ZERO RT-DETR regions, keeping strictly high-confidence lines!
    band_h = 1800
    y = 0
    while y < img_h:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected during fallback OCR")
        y2 = min(img_h, y + band_h)
        band_has_region = any(r.y2 > y + 80 and r.y1 < y2 - 80 for r in comic_regions)
        if not band_has_region:
            tile = img_rgb[y:y2, :]
            sample = tile[::8, ::8]
            # Only run the fallback full-band OCR on dark/moody panels where RT-DETR occasionally misses
            # floating white/red narration text — skips bright colorful artwork panels with zero bubbles!
            if float(np.std(sample)) > 12.0 and (float(np.mean(sample)) < 95.0 or float(np.mean(sample < 40)) > 0.35):
                fallback_lines = _run_ocr_on_tile(
                    engine,
                    tile,
                    y_offset=y,
                    full_w=img_w,
                    full_h=img_h,
                    has_top_cut=(y > 0),
                    has_bottom_cut=(y2 < img_h),
                    min_confidence=0.76,
                )
                for fl in fallback_lines:
                    alpha_chars = re.findall(r"[A-Za-zÀ-ÿ\u3040-\u9fff\uac00-\ud7af]", fl.text)
                    # Keep clear phrases (>= 4 alpha chars) OR high-confidence short real words (e.g. "SO...", "NO!", "YES")
                    if len(alpha_chars) >= 4 or (len(alpha_chars) >= 2 and fl.confidence >= 0.85):
                        all_lines.append(fl)
        if y2 >= img_h:
            break
        y += band_h - 200

    # Strip-seam safety pass: webtoon sites often slice a speech bubble right across the top (y=0)
    # or bottom (y=img_h) boundary between two consecutive images (leaving a half-bubble like "YOU'LL BE."
    # that RT-DETR misses because half the outline is on the previous image!).
    # Check ALL comic_regions (including outer `bubble` boxes) + a <0.2ms seam-bubble check so we
    # never waste 400ms of neural detection on empty panel borders while catching every real sliced bubble!
    seam_h = min(240, img_h)
    seam_bands = [(0, seam_h, True)]
    if img_h > seam_h + 100:
        seam_bands.append((max(0, img_h - seam_h), img_h, False))
    for sy1, sy2, is_top_seam in seam_bands:
        seam_has_region = any(r.y2 > sy1 + 16 and r.y1 < sy2 - 16 for r in comic_regions)
        if seam_has_region:
            continue
        seam_tile = img_rgb[sy1:sy2, :]
        # Fast pre-filter (<0.2ms): a seam-sliced speech bubble or cut caption touching y=0 / y=img_h
        # either has a bright/uniform bubble patch right against the cut edge OR sharp vertical glyph strokes.
        edge_slice = seam_tile[:48, :] if is_top_seam else seam_tile[-48:, :]
        edge_min_ch = np.min(edge_slice[::2, ::4], axis=2)
        has_open_white_bubble = float(np.mean(edge_min_ch > 215)) >= 0.10
        seam_sample = seam_tile[::4, ::4]
        if not has_open_white_bubble:
            if float(np.std(seam_sample)) <= 12.0:
                continue
            # Check horizontal intensity transitions typical of text glyphs (rejects flat margins & borders)
            gray_s = cv2.cvtColor(seam_tile[::2, ::2], cv2.COLOR_RGB2GRAY)
            dx = np.abs(np.diff(gray_s.astype(np.int16), axis=1))
            if float(np.mean(dx > 38)) < 0.018:
                continue
        seam_lines = _run_ocr_on_tile(
            engine,
            seam_tile,
            y_offset=sy1,
            full_w=img_w,
            full_h=img_h,
            has_top_cut=False,
            has_bottom_cut=False,
            min_confidence=0.72,
        )
        for fl in seam_lines:
            alpha_chars = re.findall(r"[A-Za-zÀ-ÿ\u3040-\u9fff\uac00-\ud7af]", fl.text)
            if len(alpha_chars) >= 3:
                all_lines.append(fl)

    deduped = _deduplicate_lines(all_lines)

    # Auto-script safeguard for multilingual RAWs (KO/JA) when user leaves source_lang='auto':
    # If the default model detects Hangul or Kana with modest confidence, re-run with the dedicated
    # Korean/Japanese recognition model (zero overhead on Latin/English pages!).
    if lang_hint == "auto" and deduped:
        joined = "".join(l.text for l in deduped)
        hangul_cnt = len(re.findall(r"[\uac00-\ud7af]", joined))
        kana_cnt = len(re.findall(r"[\u3040-\u30ff]", joined))
        avg_conf = sum(l.confidence for l in deduped) / len(deduped)
        if hangul_cnt >= 3 and avg_conf < 0.84:
            return detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint="ko", min_confidence=min_confidence, cancel_event=cancel_event)
        if kana_cnt >= 3 and avg_conf < 0.84:
            return detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint="ja", min_confidence=min_confidence, cancel_event=cancel_event)

    return deduped


def detect_ocr_lines(
    img_rgb: np.ndarray,
    lang_hint: str = "auto",
    min_confidence: float = 0.52,
    cancel_event: Optional[threading.Event] = None,
) -> List[OCRLine]:
    """
    Run OCR on a manga page or tall webtoon strip.
    Automatically slices strips taller than 1600px into overlapping 1400px tiles so
    tall webtoons (e.g. 900x16000) keep full crisp resolution!
    """
    engine = get_ocr_engine(lang_hint)
    img_h, img_w = img_rgb.shape[:2]

    # Standard manga page: single pass
    if img_h <= 1650:
        return _run_ocr_on_tile(
            engine,
            img_rgb,
            y_offset=0,
            full_w=img_w,
            full_h=img_h,
            has_top_cut=False,
            has_bottom_cut=False,
            min_confidence=min_confidence,
        )

    # Tall webtoon/manhwa strip: overlapping horizontal tiles
    tile_h = 1400
    overlap = 320
    step = tile_h - overlap
    all_lines: List[OCRLine] = []

    y = 0
    while y < img_h:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Client disconnected during tiled OCR")
        y2 = min(img_h, y + tile_h)
        tile = img_rgb[y:y2, :]
        has_top = y > 0
        has_bottom = y2 < img_h

        all_lines.extend(
            _run_ocr_on_tile(
                engine,
                tile,
                y_offset=y,
                full_w=img_w,
                full_h=img_h,
                has_top_cut=has_top,
                has_bottom_cut=has_bottom,
                min_confidence=min_confidence,
            )
        )
        if not has_bottom:
            break
        y += step

    deduped = _deduplicate_lines(all_lines)

    if lang_hint == "auto" and deduped:
        joined = "".join(l.text for l in deduped)
        hangul_cnt = len(re.findall(r"[\uac00-\ud7af]", joined))
        kana_cnt = len(re.findall(r"[\u3040-\u30ff]", joined))
        avg_conf = sum(l.confidence for l in deduped) / len(deduped)
        if hangul_cnt >= 3 and avg_conf < 0.84:
            return detect_ocr_lines(img_rgb, lang_hint="ko", min_confidence=min_confidence)
        if kana_cnt >= 3 and avg_conf < 0.84:
            return detect_ocr_lines(img_rgb, lang_hint="ja", min_confidence=min_confidence)

    return deduped
