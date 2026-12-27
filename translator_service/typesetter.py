"""
Server-side Comic/Manga Bubble-Shaped Typesetter (Pillow + FreeType).
Replaces crude rectangular HTML <div> overlays with real scanlation-style rendering:
- Computes the real interior horizontal profile of each speech bubble (narrower at top/bottom, wider in the middle)
- Wraps translated text dynamically to match the oval/diamond bubble contour
- Renders directly onto the cleaned image at 100% native pixel resolution using bundled comic TTF fonts
- Preserves exact text color, colored glow/halo (e.g. blood-red glow on horror text), bold/italic, and alignment!
"""
from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .style_and_inpaint import TextBubble

logger = logging.getLogger(__name__)

FONTS_DIR = Path(__file__).resolve().parent / "fonts"


def _hex_to_rgb(hex_color: str, default: Tuple[int, int, int] = (17, 17, 17)) -> Tuple[int, int, int]:
    try:
        h = (hex_color or "").lstrip("#")
        if len(h) == 6:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        pass
    return default


def _is_saturated_color(rgb: Tuple[int, int, int]) -> bool:
    c_min, c_max = min(rgb), max(rgb)
    return ((c_max - c_min) / (c_max + 1e-5)) > 0.35 and c_max > 60


def _pick_font_path(bubble: TextBubble) -> Path:
    """Choose the bundled comic TTF font best matching the original lettering style (always legible!)."""
    raw_len = len((bubble.translated_text or bubble.original_text or "").strip())
    # Reserve chunky Bangers display font strictly for short dramatic shouts/SFX on artwork (never normal bubbles!)
    if (
        bubble.is_shouting
        and raw_len <= 18
        and (bubble.is_complex_bg or bubble.bubble_kind == "free_text")
        and (FONTS_DIR / "Bangers-Regular.ttf").exists()
    ):
        return FONTS_DIR / "Bangers-Regular.ttf"
    if bubble.is_italic and (FONTS_DIR / "ComicNeue-BoldItalic.ttf").exists():
        return FONTS_DIR / "ComicNeue-BoldItalic.ttf"
    # Reserve thin Regular strictly for small side footnotes; standard speech bubbles look crispest in Comic Bold!
    if bubble.font_weight <= 450 and bubble.avg_line_h < 20.0 and (FONTS_DIR / "ComicNeue-Regular.ttf").exists():
        return FONTS_DIR / "ComicNeue-Regular.ttf"
    if (FONTS_DIR / "ComicNeue-Bold.ttf").exists():
        return FONTS_DIR / "ComicNeue-Bold.ttf"
    return FONTS_DIR / "ComicNeue-Regular.ttf"


_TYPESET_CHAR_MAP = str.maketrans({
    "\u202f": "\u00a0",
    "\u2011": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u00ab": '"',
    "\u00bb": '"',
    "\u2026": "...",
    "\u1d49": "e",
    "\u02b3": "r",
    "\u02e2": "s",
    "\u1d57": "t",
    "\u1d48": "d",
    "\u207f": "n",
    "\u00aa": "a",
    "\u00ba": "o",
    "\u00b9": "1",
    "\u00b2": "2",
    "\u00b3": "3",
    "\u2070": "0",
    "\u2074": "4",
    "\u2075": "5",
    "\u2076": "6",
    "\u2077": "7",
    "\u2078": "8",
    "\u2079": "9",
})


def _sanitize_text_for_font(text: str, font_path: Path) -> str:
    """Guarantee zero missing-glyph tofu boxes (☒) when rendering with bundled comic TTF fonts."""
    cleaned = str(text).translate(_TYPESET_CHAR_MAP)
    # Also expand French ligatures if a display font (e.g. Bangers) lacks œ/Œ
    if "Bangers" in font_path.name:
        cleaned = cleaned.replace("Œ", "OE").replace("œ", "oe")
    return cleaned


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(path), size=max(10, int(size)))
    except Exception:
        return ImageFont.load_default()


def _measure_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])


def _compute_bubble_interior(
    cleaned_rgb: np.ndarray,
    bubble: TextBubble,
    num_slices: int = 11,
) -> Optional[Tuple[int, int, List[Tuple[int, int]], bool]]:
    """
    For clean uniform speech bubbles AND rectangular/square narration boxes, measure:
    - Vertical interior height [avail_y1, avail_y2]
    - Horizontal interior spans [x_left, x_right] slice-by-slice inside the real contour
    - Whether the container is a rectangular/square narration box (straight vertical walls!)
      vs an oval/round speech bubble (tapered top & bottom).
    """
    if bubble.is_complex_bg or bubble.bubble_kind != "bubble" or bubble.align != "center":
        return None

    img_h, img_w = cleaned_rgb.shape[:2]
    bg_rgb = np.array(_hex_to_rgb(bubble.bg_color, (255, 255, 255)), dtype=np.float32)

    # Search bounds: union of parent RT-DETR bubble region AND full text box (so clipped bubble boxes never cut off lines!)
    if bubble.parent_bubble_box:
        px1, py1, px2, py2 = bubble.parent_bubble_box
        px1 = min(px1, bubble.x - 20)
        py1 = min(py1, bubble.y - 20)
        px2 = max(px2, bubble.x + bubble.w + 20)
        py2 = max(py2, bubble.y + bubble.h + 20)
    else:
        px1 = max(0, bubble.x - max(40, bubble.w // 2))
        py1 = max(0, bubble.y - max(40, bubble.h))
        px2 = min(img_w, bubble.x + bubble.w + max(40, bubble.w // 2))
        py2 = min(img_h, bubble.y + bubble.h + max(40, bubble.h))

    px1, py1 = max(0, px1), max(0, py1)
    px2, py2 = min(img_w, px2), min(img_h, py2)
    if px2 <= px1 + 20 or py2 <= py1 + 20:
        return None

    t_cx = max(px1, min(px2 - 1, bubble.x + bubble.w // 2))
    t_cy = max(py1, min(py2 - 1, bubble.y + bubble.h // 2))
    if bubble.parent_bubble_box is not None:
        p_cx = max(px1, min(px2 - 1, (px1 + px2) // 2))
        p_cy = max(py1, min(py2 - 1, (py1 + py2) // 2))
        # If the bubble box midpoint sits far horizontally from the original text center (e.g. a curved/lobe
        # speech bubble), stay anchored on the original text's X so text stays centered in its own lobe!
        cx = t_cx if abs(p_cx - t_cx) > max(45, int(bubble.w * 0.45)) else p_cx
        cy = t_cy if abs(p_cy - t_cy) > max(70, int(bubble.h * 0.85)) else p_cy
    else:
        cx = t_cx
        cy = t_cy

    # 1. Measure real vertical interior of the speech bubble by walking up & down from (cx, cy)
    col = cleaned_rgb[py1:py2, cx].astype(np.float32)
    col_is_bg = np.linalg.norm(col - bg_rgb, axis=1) < 38.0
    rel_cy = max(0, min(col.shape[0] - 1, cy - py1))

    ty = rel_cy
    while ty > 0 and col_is_bg[ty - 1]:
        ty -= 1
    by = rel_cy
    while by < col.shape[0] - 1 and col_is_bg[by + 1]:
        by += 1

    bubble_top = py1 + ty
    bubble_bot = py1 + by
    interior_h = max(bubble.h, bubble_bot - bubble_top)
    v_margin = max(16, min(40, int(interior_h * 0.14)))

    if bubble.parent_bubble_box is not None:
        # Center cleanly inside the FULL real speech bubble (prevents text sitting at the bottom of a tall bubble!)
        avail_y1 = bubble_top + v_margin
        avail_y2 = bubble_bot - v_margin
    else:
        avail_y1 = min(bubble.y, max(bubble_top + v_margin, bubble.y - int(bubble.h * 0.75)))
        avail_y2 = max(bubble.y + bubble.h, min(bubble_bot - v_margin, bubble.y + bubble.h + int(bubble.h * 0.75)))
    if avail_y2 - avail_y1 < bubble.h:
        avail_y1, avail_y2 = bubble.y, bubble.y + bubble.h

    # 2. First pass: measure raw horizontal interior walls [raw_lx, raw_rx] across all vertical slices
    raw_slices: List[Optional[Tuple[int, int, int]]] = []  # (abs_left, abs_right, row_width)
    for i in range(num_slices):
        frac = (i + 0.5) / num_slices
        yy = int(avail_y1 + frac * (avail_y2 - avail_y1))
        yy = max(0, min(img_h - 1, yy))

        row = cleaned_rgb[yy, px1:px2].astype(np.float32)
        if row.shape[0] < 10:
            raw_slices.append(None)
            continue

        is_bg = np.linalg.norm(row - bg_rgb, axis=1) < 38.0
        rel_cx = max(0, min(row.shape[0] - 1, cx - px1))

        # Walk left & right from center until hitting the dark outline (or artwork border)
        lx = rel_cx
        while lx > 0 and is_bg[lx - 1]:
            lx -= 1
        rx = rel_cx
        while rx < row.shape[0] - 1 and is_bg[rx + 1]:
            rx += 1
        raw_slices.append((px1 + lx, px1 + rx, row.shape[0]))

    # Detect rectangular / square narration boxes (including connected double-rectangles!) geometrically:
    # Check straight vertical walls across the middle 65% of slices so an open corner/seam on a
    # connected double-rectangle does not prevent clean rectangular layout!
    valid_raw = [s for s in raw_slices if s is not None]
    is_rectangular = False
    if len(valid_raw) >= 5:
        lo_i = max(0, len(valid_raw) // 6)
        hi_i = min(len(valid_raw), len(valid_raw) - lo_i)
        core = valid_raw[lo_i:hi_i] if (hi_i - lo_i) >= 3 else valid_raw
        lefts = np.array([s[0] for s in core], dtype=np.float32)
        rights = np.array([s[1] for s in core], dtype=np.float32)
        widths = rights - lefts
        mid_w = float(np.median(widths))
        min_w = float(np.min(widths))
        max_w = float(np.max(widths))
        # Use IQR (75th-25th percentile) instead of raw std so 1 open seam slice in a double-rectangle doesn't ruin detection!
        left_iqr = float(np.percentile(lefts, 75) - np.percentile(lefts, 25))
        right_iqr = float(np.percentile(rights, 75) - np.percentile(rights, 25))
        # Require at least one real enclosed border (both on single boxes, or 1 real border + 1 partitioned seam on double boxes)
        hits_left_border = float(np.median(lefts)) > px1 + 2
        hits_right_border = float(np.median(rights)) < px2 - 3
        is_enclosed = (hits_left_border and hits_right_border) or (
            bubble.parent_bubble_box is not None and (hits_left_border or hits_right_border)
        )
        if (
            mid_w >= 80.0
            and min_w >= max_w * 0.86
            and left_iqr <= 10.0
            and right_iqr <= 10.0
            and is_enclosed
        ):
            is_rectangular = True

    # 3. Build final safe horizontal spans using box-appropriate margins & width allowance
    # Check whether this bubble has REAL enclosed left & right borders (round, oval, cloud, or rectangular)
    # vs open borderless floating text on a white gutter!
    is_enclosed_bubble = False
    if valid_raw:
        all_lefts = np.array([s[0] for s in valid_raw], dtype=np.float32)
        all_rights = np.array([s[1] for s in valid_raw], dtype=np.float32)
        is_enclosed_bubble = bool(
            (float(np.median(all_lefts)) > px1 + 2)
            and (float(np.median(all_rights)) < px2 - 3)
        )

    spans: List[Tuple[int, int]] = []
    for s in raw_slices:
        if s is None:
            spans.append((bubble.x + 6, bubble.x + bubble.w - 6))
            continue
        abs_lx, abs_rx, _ = s
        raw_span_w = max(1, abs_rx - abs_lx)
        if is_rectangular:
            # Rectangular narration boxes can cleanly fill ~86% of their real full width!
            safe_margin = max(12, min(28, int(raw_span_w * 0.07)))
            left_x = abs_lx + safe_margin
            right_x = abs_rx - safe_margin
        elif is_enclosed_bubble:
            # Closed round/oval/cloud speech bubbles have real black borders: use the TRUE interior width
            # (never artificially cramp French text to 1.22x a narrow English word box!)
            safe_margin = max(14, min(30, int(raw_span_w * 0.085)))
            left_x = abs_lx + safe_margin
            right_x = abs_rx - safe_margin
        else:
            safe_margin = max(14, min(32, int(raw_span_w * 0.09)))
            left_x = abs_lx + safe_margin
            right_x = abs_rx - safe_margin
            # Cap horizontal growth ONLY on open/borderless bubbles so they don't sprawl edge-to-edge
            max_allow_w = max(bubble.w + 24, int(bubble.w * 1.24))
            if right_x - left_x > max_allow_w:
                mid_x = (left_x + right_x) // 2
                left_x = mid_x - max_allow_w // 2
                right_x = mid_x + max_allow_w // 2

        if right_x - left_x < 28:
            left_x, right_x = bubble.x + 4, bubble.x + bubble.w - 4
        spans.append((left_x, right_x))

    return avail_y1, avail_y2, spans, is_rectangular


# Short function words (FR/EN) that should NOT be left dangling alone at the end of a line
_NO_DANGLING_END_WORDS = {
    "le", "la", "les", "un", "une", "des", "du", "de", "d'", "au", "aux", "à",
    "et", "ou", "ni", "mais", "car", "donc", "or", "ne", "pas", "se", "ce", "cet",
    "ma", "ta", "sa", "mon", "ton", "son", "mes", "tes", "ses", "nos", "vos", "leur",
    "pour", "par", "sur", "sous", "dans", "avec", "sans", "chez", "vers", "en",
    "que", "qui", "quoi", "si", "il", "elle", "on", "je", "tu", "nous", "vous",
    "the", "a", "an", "of", "to", "in", "for", "on", "at", "by", "with", "from", "and", "or",
}


def _wrap_text_balanced(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    oval_shape: bool = False,
) -> List[str]:
    """
    Professional manga/webtoon typesetting line breaker (Dynamic Programming):
    - Eliminates ugly 1-word orphans (never "NE VOUS INQUIÉTEZ PAS POUR" / "ÇA."!)
    - Avoids leaving French/English prepositions & articles dangling at the end of a line
    - Balances line widths evenly, with gentle diamond/oval shaping for 3+ lines in round bubbles!
    """
    # Split on regular ASCII spaces ONLY so French NBSP ('\u00a0!' / '\u00a0?') stays glued to its word!
    words = [w for w in text.split(" ") if w]
    if not words:
        return []

    # Quick single-line check (keep short 1-2 word exclamations on 1 line)
    full_w, _ = _measure_text(draw, text, font)
    if full_w <= max_width and (len(words) <= 2 or not oval_shape or full_w <= max_width * 0.72):
        return [text]

    n = len(words)
    # Precompute width of every contiguous word span [i..j]
    span_w: dict[Tuple[int, int], int] = {}
    for i in range(n):
        for j in range(i, n):
            chunk = " ".join(words[i : j + 1])
            w, _ = _measure_text(draw, chunk, font)
            span_w[(i, j)] = w
            if j > i and w > max_width:
                break

    # Determine minimum feasible number of lines via greedy pass
    min_lines = 1
    cur_i = 0
    while cur_i < n:
        end_j = cur_i
        while end_j + 1 < n and span_w.get((cur_i, end_j + 1), max_width + 1) <= max_width:
            end_j += 1
        cur_i = end_j + 1
        if cur_i < n:
            min_lines += 1

    # Also allow +1 line when it eliminates awkward imbalance inside a round bubble
    candidate_line_counts = [min_lines]
    if oval_shape and min_lines <= 4 and n >= min_lines + 2:
        candidate_line_counts.append(min_lines + 1)

    best_overall: Optional[Tuple[float, List[str]]] = None

    for k in candidate_line_counts:
        # Target width per line (for oval bubbles with >=3 lines, middle lines get slightly wider target)
        avg_target = full_w / max(1, k)
        line_targets: List[float] = []
        for ln_idx in range(k):
            if oval_shape and k >= 3:
                # Smooth oval profile: narrower at top & bottom (~0.82), wider in the middle (~1.12)
                norm = abs((ln_idx + 0.5) / k - 0.5) * 2.0  # 0 at center, 1 at ends
                mult = 1.12 - 0.30 * (norm * norm)
                line_targets.append(min(float(max_width), avg_target * mult))
            else:
                line_targets.append(min(float(max_width), avg_target))

        # DP: dp[line_idx][start_word] = (cost, next_word_idx)
        INF = 1e18
        dp: List[List[Tuple[float, int]]] = [[(INF, -1) for _ in range(n + 1)] for _ in range(k + 1)]
        dp[k][n] = (0.0, n)

        for ln_idx in range(k - 1, -1, -1):
            t_w = max(20.0, line_targets[ln_idx])
            is_last = (ln_idx == k - 1)
            for i in range(n):
                best_cost = INF
                best_next = -1
                for j in range(i, n - (k - 1 - ln_idx)):
                    w = span_w.get((i, j), max_width + 1)
                    if j > i and w > max_width:
                        break
                    if w > max_width:
                        # Single super-long word forced onto its own line
                        overflow_pen = ((w - max_width) / max(1.0, float(max_width))) ** 2 * 50.0
                    else:
                        overflow_pen = 0.0

                    next_cost = dp[ln_idx + 1][j + 1][0]
                    if next_cost >= INF * 0.5:
                        continue

                    # Width deviation from ideal target
                    diff_ratio = (w - t_w) / max(1.0, float(max_width))
                    cost = (diff_ratio * diff_ratio) * 10.0 + overflow_pen

                    # Strong anti-orphan penalty: never leave 1 tiny word alone on the last line (e.g. "ÇA.")
                    word_count = j - i + 1
                    line_str = " ".join(words[i : j + 1])
                    if is_last and k >= 2:
                        if word_count == 1 and len(line_str) <= 5:
                            cost += 14.0
                        elif word_count == 1 and w < max_width * 0.32:
                            cost += 6.5

                    # Penalize dangling short prepositions/articles at the end of non-final lines (e.g. "... POUR")
                    if not is_last:
                        last_w = words[j].strip(".,!?;:\"'()[]").lower()
                        if last_w in _NO_DANGLING_END_WORDS:
                            cost += 3.2
                        # Also avoid leaving a single tiny word alone on the very first line when multi-word exists
                        if ln_idx == 0 and word_count == 1 and len(line_str) <= 4:
                            cost += 5.0

                    total = cost + next_cost
                    if total < best_cost:
                        best_cost = total
                        best_next = j + 1
                dp[ln_idx][i] = (best_cost, best_next)

        if dp[0][0][0] < INF * 0.5:
            # Slight preference for fewer lines unless adding 1 line significantly improves balance
            final_score = dp[0][0][0] + (k - min_lines) * 1.4
            lines_out: List[str] = []
            idx_w = 0
            for ln_idx in range(k):
                nxt = dp[ln_idx][idx_w][1]
                lines_out.append(" ".join(words[idx_w:nxt]))
                idx_w = nxt
            if best_overall is None or final_score < best_overall[0]:
                best_overall = (final_score, lines_out)

    if best_overall is not None:
        return best_overall[1]

    # Fallback greedy wrap (only if text has > 40 words or unusual edge case)
    lines_fb: List[str] = []
    cur: List[str] = []
    for word in words:
        trial = " ".join(cur + [word])
        tw, _ = _measure_text(draw, trial, font)
        if cur and tw > max_width:
            lines_fb.append(" ".join(cur))
            cur = [word]
        else:
            cur.append(word)
    if cur:
        lines_fb.append(" ".join(cur))
    return lines_fb


def _fit_bubble_layout(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_path: Path,
    box_w: int,
    box_h: int,
    orig_line_h: float,
    oval_shape: bool,
    avail_y1: int,
    avail_y2: int,
    spans: Optional[List[Tuple[int, int]]],
    is_rectangular: bool = False,
) -> Tuple[ImageFont.FreeTypeFont, List[str], int, int]:
    """
    Binary-search the optimal comic font size anchored to original visual cap-height and
    the REAL interior height/width (adapts cleanly to both round bubbles and rectangular narration boxes!).
    Returns (font, lines, line_step, start_y).
    """
    avail_h = max(box_h, avail_y2 - avail_y1)
    eff_h = max(16, avail_h - 4)
    line_spacing_mult = 1.20 if is_rectangular else 1.18

    # Effective target width: use median width of the middle slices (where the bubble is widest)
    if spans:
        mid_lo = len(spans) // 4
        mid_hi = max(mid_lo + 1, len(spans) - mid_lo)
        mid_widths = [r - l for (l, r) in spans[mid_lo:mid_hi]]
        med_w = max(36, int(np.median(mid_widths)))
        if is_rectangular:
            # Rectangular narration boxes look crispest filling ~94% of the padded inner width evenly
            eff_w = max(36, int(med_w * 0.94))
        else:
            # For spacious round bubbles, use ~90% of inner width (or 86% for very short phrases)
            aspect = med_w / max(1.0, float(avail_h))
            eff_w = max(36, int(med_w * 0.86)) if (oval_shape and 0.65 <= aspect <= 1.55 and len(text) <= 45) else max(36, int(med_w * 0.92))
    else:
        med_w = max(36, box_w - 8)
        eff_w = med_w

    # FreeType cap-height of ComicNeue is ~0.72 * font.size.
    # For spacious enclosed round bubbles & rectangular narration boxes, scale up comfortably so ALL bubbles
    # fill consistently (never tiny text with huge empty white margins!).
    if is_rectangular and min(avail_h, med_w) >= 110:
        rect_comfort_cap = int(min(avail_h, med_w) * 0.175)
        max_font = int(min(68, max(22, orig_line_h * 1.48, rect_comfort_cap)))
    else:
        bubble_comfort_cap = int(min(avail_h, med_w) * 0.175) if (oval_shape and min(avail_h, med_w) >= 120) else 0
        max_font = int(min(68, max(22, orig_line_h * 1.38, bubble_comfort_cap)))
    min_font = 13

    best_font = _load_font(font_path, min_font)
    best_lines = _wrap_text_balanced(draw, text, best_font, eff_w, oval_shape=oval_shape)
    best_lh = max(14, int(min_font * line_spacing_mult))
    best_start_y = avail_y1 + max(0, (avail_h - best_lh * len(best_lines)) // 2)

    lo, hi = min_font, max_font
    while lo <= hi:
        mid = (lo + hi) // 2
        font = _load_font(font_path, mid)
        lines = _wrap_text_balanced(draw, text, font, eff_w, oval_shape=oval_shape)
        _, sample_h = _measure_text(draw, "ÉgQ", font)
        line_step = max(int(mid * line_spacing_mult), int(sample_h * 1.12))
        total_h = line_step * len(lines)
        start_y = avail_y1 + max(0, (avail_h - total_h) // 2)

        # Verify each line fits cleanly inside the bubble's real width at THAT line's exact Y position!
        fits_oval = True
        if spans and len(lines) > 0:
            span_h = max(1, avail_y2 - avail_y1)
            for idx, ln in enumerate(lines):
                line_cy = start_y + (idx + 0.5) * line_step
                frac = max(0.0, min(0.999, (line_cy - avail_y1) / span_h))
                s_idx = int(frac * len(spans))
                slice_w = max(24, spans[s_idx][1] - spans[s_idx][0])
                lw, _ = _measure_text(draw, ln, font)
                if lw > slice_w * 0.94:
                    fits_oval = False
                    break
        else:
            max_line_w = max((_measure_text(draw, ln, font)[0] for ln in lines), default=0)
            if max_line_w > eff_w:
                fits_oval = False

        if fits_oval and total_h <= eff_h + 2:
            best_font = font
            best_lines = lines
            best_lh = line_step
            best_start_y = start_y
            lo = mid + 1
        else:
            hi = mid - 1

    return best_font, best_lines, best_lh, best_start_y


def render_translated_bubbles_onto_image(
    cleaned_rgb: np.ndarray,
    bubbles: List[TextBubble],
) -> np.ndarray:
    """
    Render all translated bubbles directly onto the cleaned manga/webtoon page at native resolution
    using local-crop glow compositing (memory-safe even on 16,000px webtoon strips!).
    """
    if not bubbles:
        return cleaned_rgb.copy()

    base_img = Image.fromarray(cleaned_rgb)
    if base_img.mode != "RGB":
        base_img = base_img.convert("RGB")
    img_w, img_h = base_img.size
    draw = ImageDraw.Draw(base_img)

    for bubble in bubbles:
        raw_tr = (bubble.translated_text or bubble.original_text or "").strip()
        if not raw_tr:
            continue

        font_path = _pick_font_path(bubble)
        clean_tr = _sanitize_text_for_font(raw_tr, font_path)
        display_text = clean_tr.upper() if bubble.is_uppercase else clean_tr
        interior = _compute_bubble_interior(cleaned_rgb, bubble)
        if interior is not None:
            avail_y1, avail_y2, spans, is_rectangular = interior
            oval_shape = not is_rectangular
        else:
            avail_y1, avail_y2, spans, is_rectangular = bubble.y, bubble.y + bubble.h, None, False
            oval_shape = False

        font, lines, line_step, start_y = _fit_bubble_layout(
            draw,
            display_text,
            font_path,
            bubble.w,
            bubble.h,
            bubble.avg_line_h,
            oval_shape=oval_shape,
            avail_y1=avail_y1,
            avail_y2=avail_y2,
            spans=spans,
            is_rectangular=is_rectangular,
        )
        if not lines:
            continue

        text_rgb = _hex_to_rgb(bubble.text_color, (17, 17, 17))
        bg_rgb = _hex_to_rgb(bubble.bg_color, (255, 255, 255))
        stroke_rgb = _hex_to_rgb(bubble.stroke_color) if bubble.stroke_color else None

        bg_lum = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
        text_lum = 0.299 * text_rgb[0] + 0.587 * text_rgb[1] + 0.114 * text_rgb[2]

        # Readability guard: on light/white speech bubbles, keep text crisp and dark enough to read cleanly
        if bg_lum >= 180 and text_lum > 155 and not bubble.is_complex_bg:
            text_rgb = (24, 24, 28)
            text_lum = 24.5

        # Safety guard: NEVER draw a stroke of the same color as the text (prevents bloated marshmallow letters!)
        if stroke_rgb is not None:
            rgb_dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(text_rgb, stroke_rgb)))
            if rgb_dist < 55.0:
                stroke_rgb = None

        # Colored outer glow ONLY belongs on dark/black horror panels with bright text — NEVER on white bubbles!
        has_colored_glow = bool(
            stroke_rgb
            and _is_saturated_color(stroke_rgb)
            and bg_lum < 95
            and text_lum > 165
        )

        stroke_w = 0
        if has_colored_glow and stroke_rgb:
            stroke_w = max(1, min(2, int(font.size * 0.05)))
        elif bubble.is_complex_bg and stroke_rgb:
            if bg_lum < 70 and text_lum > 180:
                stroke_w = max(1, min(2, int(font.size * 0.05)))
            else:
                stroke_w = max(2, min(3, int(font.size * 0.09)))

        placed: List[Tuple[int, int, int, int, str]] = []
        span_h = max(1, avail_y2 - avail_y1)
        for idx, line in enumerate(lines):
            lw, lh = _measure_text(draw, line, font)
            ly = start_y + idx * line_step

            if bubble.align == "left":
                lx = bubble.x + 2
            elif bubble.align == "right":
                lx = bubble.x + bubble.w - lw - 2
            else:
                if spans:
                    line_cy = ly + 0.5 * line_step
                    frac = max(0.0, min(0.999, (line_cy - avail_y1) / span_h))
                    s_idx = int(frac * len(spans))
                    slice_cx = (spans[s_idx][0] + spans[s_idx][1]) // 2
                    lx = slice_cx - lw // 2
                else:
                    lx = bubble.x + (bubble.w - lw) // 2

            lx = max(2, min(img_w - lw - 2, lx))
            ly = max(2, min(img_h - lh - 2, ly))
            placed.append((lx, ly, lw, lh, line))

        # Local-crop colored outer glow (uses < 1 MB instead of 58 MB full-strip RGBA!)
        if has_colored_glow and stroke_rgb is not None and placed:
            pad = max(18, int(font.size * 0.6))
            gx1 = max(0, min(p[0] for p in placed) - pad)
            gy1 = max(0, min(p[1] for p in placed) - pad)
            gx2 = min(img_w, max(p[0] + p[2] for p in placed) + pad)
            gy2 = min(img_h, max(p[1] + p[3] for p in placed) + pad)
            gw, gh = max(1, gx2 - gx1), max(1, gy2 - gy1)

            glow_crop = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
            glow_draw = ImageDraw.Draw(glow_crop)
            glow_sw = max(4, int(font.size * 0.14))
            for lx, ly, _, _, line in placed:
                glow_draw.text(
                    (lx - gx1, ly - gy1),
                    line,
                    font=font,
                    fill=(*stroke_rgb, 255),
                    stroke_width=glow_sw,
                    stroke_fill=(*stroke_rgb, 255),
                )
            wide_glow = glow_crop.filter(ImageFilter.GaussianBlur(radius=max(3.0, font.size * 0.10)))
            tight_glow = glow_crop.filter(ImageFilter.GaussianBlur(radius=1.5))

            patch_rgba = base_img.crop((gx1, gy1, gx2, gy2)).convert("RGBA")
            patch_rgba = Image.alpha_composite(patch_rgba, wide_glow)
            patch_rgba = Image.alpha_composite(patch_rgba, tight_glow)
            base_img.paste(patch_rgba.convert("RGB"), (gx1, gy1))
            draw = ImageDraw.Draw(base_img)

        # Crisp razor-sharp text directly on base_img (zero full-strip RGBA layer copies!)
        for lx, ly, _, _, line in placed:
            draw.text(
                (lx, ly),
                line,
                font=font,
                fill=text_rgb,
                stroke_width=stroke_w,
                stroke_fill=stroke_rgb if (stroke_w > 0 and stroke_rgb) else None,
            )

    return np.array(base_img)
