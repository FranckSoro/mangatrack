"""
Server-side Multilingual Pro Comic/Manga Typesetter (Pillow + FreeType + OpenCV + pyphen).
Scanlation-grade rendering directly onto the cleaned image at native resolution (VPS 2 vCPU / 2 GB friendly):
- Role-based open-source comic/manhwa font pack (Dialogue, Narration, Thought, Shout, System, Whisper)
  with complete Extended Latin accents (FR/EN/ES/DE/IT/PT) + CJK/Hangul fallback
- Real bubble interior contour via cv2.distanceTransform (works on white, gradient, spiky, dark & curved bubbles!)
- Multilingual balanced DP line breaking + pyphen syllabic hyphenation + CJK kinsoku character wrapping
- Page-level font-size harmonization + subtle horizontal micro-condensing (down to 0.92x) for tight bubbles
- Optical vertical centering (compensating FreeType accent offsets) + 2x local-patch supersampling
  for razor-sharp strokes, colored glows, drop shadows, text gradients, and tilted text rotation!
"""
from __future__ import annotations

import logging
import math
import re
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .font_manager import (
    FONTS_DIR,
    _TYPESET_CHAR_MAP,
    _find_cjk_fallback_font,
    _font_cap_metrics_ratio,
    _get_hyphenator,
    _hex_to_rgb,
    _is_saturated_color,
    _load_font,
    _load_font_cached,
    _measure_cap_metrics,
    _measure_text,
    _measure_width,
    _pick_font_path,
    _sanitize_text_for_font,
)
from .style_and_inpaint import TextBubble, _build_safe_bubble_interior_mask

logger = logging.getLogger(__name__)


def _compute_bubble_interior(
    cleaned_rgb: np.ndarray,
    bubble: TextBubble,
    num_slices: int = 13,
) -> Optional[Tuple[int, int, List[Tuple[int, int]], bool, int]]:
    """
    Compute the real interior horizontal spans of ANY speech bubble (white, parchment, gradient,
    spiky, curved, or solid dark horror!) directly from the cleaned image using CIELAB interior mask
    + Euclidean Distance Transform:
    - Finds the true optical center even in irregular/spiky bubbles
    - Trims narrow spike tips automatically so text never collides with spiky edges
    - Detects rectangular narration boxes cleanly for full-width straight alignment
    """
    if bubble.bubble_kind != "bubble" or bubble.align != "center":
        return None
    if bubble.bg_mode == "complex" and bubble.is_complex_bg:
        return None

    img_h, img_w = cleaned_rgb.shape[:2]
    bg_rgb = _hex_to_rgb(bubble.bg_color, (255, 255, 255))

    is_part = bool(getattr(bubble, "is_partitioned_lobe", False))
    if bubble.parent_bubble_box:
        px1, py1, px2, py2 = bubble.parent_bubble_box
        if not is_part:
            px1 = min(px1, bubble.x - 16)
            py1 = min(py1, bubble.y - 16)
            px2 = max(px2, bubble.x + bubble.w + 16)
            py2 = max(py2, bubble.y + bubble.h + 16)
    else:
        px1 = max(0, bubble.x - max(36, bubble.w // 2))
        py1 = max(0, bubble.y - max(36, bubble.h // 2))
        px2 = min(img_w, bubble.x + bubble.w + max(36, bubble.w // 2))
        py2 = min(img_h, bubble.y + bubble.h + max(36, bubble.h // 2))

    px1, py1 = max(0, px1), max(0, py1)
    px2, py2 = min(img_w, px2), min(img_h, py2)
    if px2 <= px1 + 24 or py2 <= py1 + 24:
        return None

    # Reuse the already-computed CIELAB interior mask from clean_bubbles_inpaint (~0.1ms instead of re-running flood-fill!)
    cached_int = getattr(bubble, "_cached_interior", None)
    interior_mask = None
    if cached_int is not None:
        cbx1, cby1, cmask = cached_int
        cbx2 = cbx1 + cmask.shape[1]
        cby2 = cby1 + cmask.shape[0]
        if is_part:
            cx1, cy1 = max(cbx1, px1), max(cby1, py1)
            cx2, cy2 = min(cbx2, px2), min(cby2, py2)
            if cx2 > cx1 + 24 and cy2 > cy1 + 24:
                px1, py1, px2, py2 = cx1, cy1, cx2, cy2
                interior_mask = cmask[(cy1 - cby1):(cy2 - cby1), (cx1 - cbx1):(cx2 - cbx1)].copy()
        else:
            px1, py1, px2, py2 = cbx1, cby1, cbx2, cby2
            interior_mask = cmask

    if interior_mask is None:
        full_box = getattr(bubble, "full_bubble_box", None)
        if is_part and full_box is not None:
            fx1, fy1 = max(0, full_box[0] - 10), max(0, full_box[1] - 10)
            fx2, fy2 = min(img_w, full_box[2] + 10), min(img_h, full_box[3] + 10)
            full_mask = _build_safe_bubble_interior_mask(cleaned_rgb, fx1, fy1, fx2, fy2, bg_rgb, lines=None)
            if full_mask is None:
                return None
            cx1, cy1 = max(fx1, px1), max(fy1, py1)
            cx2, cy2 = min(fx2, px2), min(fy2, py2)
            if cx2 <= cx1 + 24 or cy2 <= cy1 + 24:
                return None
            px1, py1, px2, py2 = cx1, cy1, cx2, cy2
            interior_mask = full_mask[(cy1 - fy1):(cy2 - fy1), (cx1 - fx1):(cx2 - fx1)].copy()
        else:
            interior_mask = _build_safe_bubble_interior_mask(cleaned_rgb, px1, py1, px2, py2, bg_rgb, lines=None)
    if interior_mask is None or cv2.countNonZero(interior_mask) < 120:
        return None

    # Distance transform gives true optical core and trims narrow pointy spikes on shout bubbles!
    dist_map = cv2.distanceTransform(interior_mask, cv2.DIST_L2, 5)
    max_dist = float(np.max(dist_map))
    if max_dist < 10.0:
        return None

    shape = (getattr(bubble, "bubble_shape", None) or "round").lower()
    is_rectangular = (shape == "rect")

    # For spiky / radiant / cloud bubbles, trim outer spikes/rays generously (0.20*R) so text sits
    # dead-center inside the calm clear white core and NEVER touches jagged/golden tips!
    if shape in ("spiky", "radiant"):
        usable_mask = (dist_map >= max(4.0, max_dist * 0.20)).astype(np.uint8) * 255
        if cv2.countNonZero(usable_mask) < 120:
            usable_mask = (dist_map >= max(3.0, max_dist * 0.12)).astype(np.uint8) * 255
        if cv2.countNonZero(usable_mask) < 120:
            usable_mask = interior_mask
    elif shape == "cloud":
        usable_mask = (dist_map >= max(3.0, max_dist * 0.14)).astype(np.uint8) * 255
        if cv2.countNonZero(usable_mask) < 120:
            usable_mask = interior_mask
    elif is_rectangular:
        usable_mask = interior_mask
    else:
        usable_mask = (dist_map >= max(3.0, max_dist * 0.08)).astype(np.uint8) * 255
        if cv2.countNonZero(usable_mask) < 120:
            usable_mask = interior_mask

    # Tail-immune vertical bounds: exclude narrow upward/downward speech tails (width < 34% of max width)
    # so short bubbles like "NON." with an upward tail center dead-middle inside the round body!
    row_widths = np.count_nonzero(usable_mask, axis=1)
    max_row_w = int(np.max(row_widths)) if row_widths.size > 0 else 0
    if max_row_w < 20:
        return None
    body_ys = np.where(row_widths >= max(16, int(max_row_w * 0.34)))[0]
    if body_ys.size < 16:
        body_ys = np.where(row_widths > 0)[0]
    if body_ys.size < 12:
        return None

    top_y = int(body_ys[0]) + py1
    bot_y = int(body_ys[-1]) + py1

    # Semi-transparent top bubble support (e.g. translucent white top over artwork + pure white bottom):
    # ONLY extend upward if the upper band inside parent_bubble_box is ACTUALLY bright translucent white
    # across its middle 50% width (prevents an upward speech tail over dark panel art from pulling "NON." up!).
    translucent_top_ext = False
    if (not is_part) and bubble.parent_bubble_box is not None:
        pb_x1, pb_y1, pb_x2, pb_y2 = bubble.parent_bubble_box
        pb_w = max(1, pb_x2 - pb_x1)
        pb_h = max(1, pb_y2 - pb_y1)
        if (top_y - pb_y1) > max(38, int(pb_h * 0.22)) and (bot_y - top_y) < int(pb_h * 0.80):
            est_top = pb_y1 + max(16, int(pb_h * 0.16))
            band_y1 = max(0, est_top)
            band_y2 = min(img_h, top_y - 4)
            band_x1 = max(0, pb_x1 + int(pb_w * 0.25))
            band_x2 = min(img_w, pb_x2 - int(pb_w * 0.25))
            if band_y2 > band_y1 + 8 and band_x2 > band_x1 + 20:
                upper_band = cleaned_rgb[band_y1:band_y2, band_x1:band_x2].astype(np.float32)
                upper_lum = 0.299 * upper_band[:, :, 0] + 0.587 * upper_band[:, :, 1] + 0.114 * upper_band[:, :, 2]
                # Translucent white veil over artwork is bright (>= 165 luminance across >= 65% of center width);
                # a narrow white speech tail over dark panel art fails this check!
                if float(np.mean(upper_lum >= 165.0)) >= 0.65:
                    top_y = est_top
                    translucent_top_ext = True

    interior_h = bot_y - top_y
    # Invariant 1: a true bubble interior MUST actually cover the original text's vertical range
    # and cannot be shorter than the original text block itself (rejects tiny top/side fragments
    # trapped between speedlines inside textured or semi-transparent bubbles!).
    v_overlap = max(0, min(bot_y, bubble.y + bubble.h) - max(top_y, bubble.y))
    if interior_h < int(bubble.h * 0.82) or v_overlap < int(bubble.h * 0.65):
        return None

    interior_h = max(bubble.h, interior_h)

    # Balanced vertical breathing room (clean margin without shrinking medium bubbles unnecessarily)
    if is_rectangular:
        v_margin = max(10, min(26, int(interior_h * 0.10)))
    elif shape in ("spiky", "radiant", "cloud"):
        v_margin = max(14, min(36, int(interior_h * 0.13)))
    else:
        v_margin = max(12, min(32, int(interior_h * 0.115)))

    avail_y1 = top_y + v_margin
    avail_y2 = bot_y - v_margin
    if avail_y2 - avail_y1 < max(28, int(bubble.h * 0.65)):
        avail_y1, avail_y2 = top_y + 6, bot_y - 6

    # Find optical center X: for partitioned double-bubble lobes, stay strictly anchored near
    # the lobe's own text center so lines NEVER drift sideways into the open neck!
    _, opt_cx_rel = np.unravel_index(int(np.argmax(dist_map)), dist_map.shape)
    opt_cx = px1 + int(opt_cx_rel)
    text_cx = bubble.x + bubble.w // 2
    if is_part and abs(opt_cx - text_cx) > max(20, int(bubble.w * 0.22)):
        opt_cx = text_cx

    # Measure slice-by-slice horizontal spans directly from usable_mask (with elliptical fallback
    # for the clean translucent upper extension on semi-transparent panel-crossing bubbles)
    raw_slices: List[Optional[Tuple[int, int]]] = []
    half_body_w = max_row_w / 2.0
    body_cy = (top_y + bot_y) / 2.0
    body_ry = max(1.0, (bot_y - top_y) / 2.0)
    for i in range(num_slices):
        frac = (i + 0.5) / num_slices
        yy = int(avail_y1 + frac * (avail_y2 - avail_y1))
        rel_y = yy - py1
        row_xs = np.where(usable_mask[rel_y] > 0)[0] if (0 <= rel_y < usable_mask.shape[0]) else np.array([], dtype=int)
        if row_xs.size < 12:
            if translucent_top_ext:
                dy_norm = min(0.95, abs(yy - body_cy) / body_ry)
                est_hw = int(half_body_w * math.sqrt(max(0.15, 1.0 - dy_norm * dy_norm)))
                raw_slices.append((max(px1 + 8, opt_cx - est_hw), min(px2 - 8, opt_cx + est_hw)))
            else:
                raw_slices.append(None)
            continue

        splits = np.where(np.diff(row_xs) > 1)[0]
        runs = np.split(row_xs, splits + 1)
        best_run = max(
            runs,
            key=lambda r: (1 if (px1 + int(r[0]) <= opt_cx <= px1 + int(r[-1])) else 0, int(r[-1] - r[0])),
        )
        raw_slices.append((px1 + int(best_run[0]), px1 + int(best_run[-1])))

    valid_raw = [s for s in raw_slices if s is not None]
    if not valid_raw:
        return None

    # Geometric double-check for rectangular narration boxes (in case shape wasn't pre-tagged)
    if not is_rectangular and len(valid_raw) >= 5:
        lo_i = max(0, len(valid_raw) // 6)
        hi_i = min(len(valid_raw), len(valid_raw) - lo_i)
        core = valid_raw[lo_i:hi_i] if (hi_i - lo_i) >= 3 else valid_raw
        lefts = np.array([s[0] for s in core], dtype=np.float32)
        rights = np.array([s[1] for s in core], dtype=np.float32)
        widths = rights - lefts
        if (
            float(np.median(widths)) >= 80.0
            and float(np.min(widths)) >= float(np.max(widths)) * 0.88
            and float(np.percentile(lefts, 75) - np.percentile(lefts, 25)) <= 9.0
            and float(np.percentile(rights, 75) - np.percentile(rights, 25)) <= 9.0
        ):
            is_rectangular = True

    spans: List[Tuple[int, int]] = []
    med_left = int(np.median([s[0] for s in valid_raw]))
    med_right = int(np.median([s[1] for s in valid_raw]))
    for s in raw_slices:
        if s is None:
            abs_lx, abs_rx = med_left, med_right
        else:
            abs_lx, abs_rx = s
        raw_w = max(1, abs_rx - abs_lx)
        if is_rectangular:
            safe_margin = max(12, min(26, int(raw_w * 0.085)))
        elif shape in ("spiky", "radiant", "cloud"):
            safe_margin = max(16, min(36, int(raw_w * 0.125)))
        else:
            safe_margin = max(14, min(32, int(raw_w * 0.11)))

        left_x = abs_lx + safe_margin
        right_x = abs_rx - safe_margin
        if right_x - left_x < 32:
            shrink = max(4, min(10, raw_w // 10))
            left_x = abs_lx + shrink
            right_x = abs_rx - shrink
        if right_x - left_x < 28:
            left_x, right_x = max(px1 + 4, bubble.x + 2), min(px2 - 4, bubble.x + bubble.w - 2)
        spans.append((left_x, right_x))

    # Invariant 2: core horizontal width MUST be at least ~75% of the original text width
    # (rejects narrow vertical strips trapped between speedlines inside huge starburst bubbles!).
    lo_c = len(spans) // 4
    hi_c = max(lo_c + 1, len(spans) - lo_c)
    core_spans = spans[lo_c:hi_c]
    core_widths_check = [r - l for (l, r) in core_spans] if core_spans else [r - l for (l, r) in spans]
    if core_widths_check and float(np.median(core_widths_check)) < max(36.0, bubble.w * 0.72):
        return None

    # Single unified optical center axis for the entire bubble (prevents jagged zigzag alignment
    # across asymmetric spikes/rays!): anchor cleanly to core-slice median center, clamped safely inside core.
    core_centers = [(l + r) / 2.0 for (l, r) in core_spans]
    med_cx = int(round(float(np.median(core_centers)))) if core_centers else opt_cx
    core_l_med = int(round(float(np.median([l for (l, _) in core_spans])))) if core_spans else med_left
    core_r_med = int(round(float(np.median([r for (_, r) in core_spans])))) if core_spans else med_right
    core_w_med = max(24, core_r_med - core_l_med)
    # Blend gently toward distance-transform peak only when opt_cx stays inside the central 50% of core width
    if (core_l_med + core_w_med * 0.25) <= opt_cx <= (core_r_med - core_w_med * 0.25):
        block_cx = int(round(0.75 * med_cx + 0.25 * opt_cx))
    else:
        block_cx = med_cx
    if is_part and abs(block_cx - text_cx) > max(20, int(bubble.w * 0.22)):
        block_cx = text_cx

    return avail_y1, avail_y2, spans, is_rectangular, block_cx


# Short function words across FR / EN / ES / DE / IT / PT that should NOT dangle at the end of a line
_NO_DANGLING_END_WORDS = {
    # French
    "le", "la", "les", "un", "une", "des", "du", "de", "d'", "au", "aux", "à",
    "et", "ou", "ni", "mais", "car", "donc", "or", "ne", "pas", "se", "ce", "cet",
    "ma", "ta", "sa", "mon", "ton", "son", "mes", "tes", "ses", "nos", "vos", "leur",
    "pour", "par", "sur", "sous", "dans", "avec", "sans", "chez", "vers", "en",
    "que", "qui", "quoi", "si", "il", "elle", "on", "je", "tu", "nous", "vous",
    # English
    "the", "a", "an", "of", "to", "in", "for", "on", "at", "by", "with", "from", "and", "or", "is", "it",
    # Spanish
    "el", "los", "las", "del", "al", "y", "o", "en", "con", "sin", "por", "para", "su", "mi", "tu", "es",
    # German
    "der", "die", "das", "ein", "eine", "und", "oder", "in", "im", "am", "an", "zu", "zum", "zur", "mit", "von", "für",
    # Italian
    "il", "lo", "gli", "di", "da", "che", "con", "per", "tra", "fra", "su", "ed",
    # Portuguese
    "os", "as", "um", "uma", "do", "da", "dos", "das", "no", "na", "em", "com", "por", "para", "e",
}

_CJK_NO_LINE_START = set("。、．，！？!?…」』）】》〉・ー〜～")
_CJK_NO_LINE_END = set("「『（【《〈")


def _wrap_cjk_balanced(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
) -> List[str]:
    """Character-level line wrapper for Japanese/Chinese (no spaces) respecting kinsoku punctuation rules."""
    chars = list(text.strip())
    if not chars:
        return []
    lines: List[str] = []
    cur = ""
    for ch in chars:
        trial = cur + ch
        tw, _ = _measure_text(draw, trial, font)
        if cur and tw > max_width:
            if ch in _CJK_NO_LINE_START:
                # Keep closing punctuation on current line rather than starting next line with 。/！
                lines.append(trial)
                cur = ""
            elif cur[-1] in _CJK_NO_LINE_END and len(cur) > 1:
                lines.append(cur[:-1])
                cur = cur[-1] + ch
            else:
                lines.append(cur)
                cur = ch
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def _hyphenate_overflow_words(
    draw: ImageDraw.ImageDraw,
    words: List[str],
    font: ImageFont.FreeTypeFont,
    max_width: int,
    target_lang: str,
) -> List[str]:
    """
    Use pyphen multilingual syllabic hyphenation ONLY for words that are too wide for max_width
    (vital when long FR/DE/ES words must fit inside a narrow vertical Japanese bubble!).
    """
    hyph = _get_hyphenator(target_lang)
    if hyph is None:
        return words

    out: List[str] = []
    for word in words:
        w = _measure_width(draw, word, font)
        if w <= max_width * 0.98 or len(word) < 8:
            out.append(word)
            continue

        # 1) If word already has an explicit natural hyphen (e.g. ENVISAGEZ-VOUS, PEUT-ÊTRE, N'EST-CE),
        #    split cleanly at the existing hyphen FIRST instead of breaking mid-word (ENVISA- / GEZ-VOUS)!
        if "-" in word and not word.startswith("-") and not word.endswith("-"):
            h_parts = word.split("-")
            split_tokens = [p + "-" for p in h_parts[:-1]] + [h_parts[-1]]
            if all(p for p in split_tokens):
                out.extend(split_tokens)
                continue

        # 2) Otherwise ask pyphen for the cleanest syllabic split of a genuinely overflowing word
        m = re.match(r"^([A-Za-zÀ-ÿ']+)(.*)$", word)
        if not m:
            out.append(word)
            continue
        core, suffix = m.group(1), m.group(2)
        if len(core) < 8:
            out.append(word)
            continue

        best_pair: Optional[Tuple[str, str]] = None
        for left_part, right_part in hyph.iterate(core):
            if len(left_part) < 3 or len(right_part) < 3:
                continue
            cand_l = left_part + "-"
            lw, _ = _measure_text(draw, cand_l, font)
            if lw <= max_width * 0.96:
                best_pair = (cand_l, right_part + suffix)
                break
        if best_pair is not None:
            out.append(best_pair[0])
            out.append(best_pair[1])
        else:
            out.append(word)
    return out


def _wrap_text_balanced(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    oval_shape: bool = False,
    target_lang: str = "fr",
    allow_hyphenation: bool = True,
) -> List[str]:
    """
    Multilingual scanlation line breaker (Dynamic Programming):
    - Handles CJK (JA/ZH) via kinsoku character wrapping
    - Uses pyphen syllabic hyphenation on overflowing Latin words in narrow bubbles
    - Eliminates 1-word orphans and dangling short prepositions across FR/EN/ES/DE/IT/PT
    - Balances line widths with diamond/oval shaping for 3+ lines in round/spiky bubbles
    """
    lang_code = (target_lang or "fr").split("-")[0].lower()
    if lang_code in ("ja", "zh") and " " not in text:
        return _wrap_cjk_balanced(draw, text, font, max_width)

    # Split on regular ASCII spaces ONLY so NBSP ('\u00a0!' / '\u00a0?') stays glued to its word!
    words = [w for w in text.split(" ") if w]
    if not words:
        return []

    if allow_hyphenation:
        words = _hyphenate_overflow_words(draw, words, font, max_width, target_lang)

    # Quick single-line check (keep short 1-2 word exclamations on 1 line)
    joined_all = " ".join(words)
    full_w = _measure_width(draw, joined_all, font)
    if full_w <= max_width and (len(words) <= 2 or not oval_shape or full_w <= max_width * 0.72):
        return [joined_all]

    n = len(words)
    space_w = max(2, _measure_width(draw, " ", font))
    word_ws = [_measure_width(draw, w, font) for w in words]
    span_w: dict[Tuple[int, int], int] = {}
    for i in range(n):
        acc = 0
        for j in range(i, n):
            acc = word_ws[j] if j == i else (acc + space_w + word_ws[j])
            span_w[(i, j)] = acc
            if j > i and acc > max_width:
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

    candidate_line_counts = [min_lines]
    if oval_shape and min_lines <= 5 and n >= min_lines + 2:
        candidate_line_counts.append(min_lines + 1)

    best_overall: Optional[Tuple[float, List[str]]] = None

    for k in candidate_line_counts:
        avg_target = full_w / max(1, k)
        line_targets: List[float] = []
        for ln_idx in range(k):
            if oval_shape and k >= 3:
                # Smooth diamond/oval profile: narrower at top & bottom (~0.78), wider in middle (~1.14)
                norm = abs((ln_idx + 0.5) / k - 0.5) * 2.0
                mult = 1.14 - 0.36 * (norm * norm)
                line_targets.append(min(float(max_width), avg_target * mult))
            else:
                line_targets.append(min(float(max_width), avg_target))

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
                        overflow_pen = ((w - max_width) / max(1.0, float(max_width))) ** 2 * 60.0
                    else:
                        overflow_pen = 0.0

                    next_cost = dp[ln_idx + 1][j + 1][0]
                    if next_cost >= INF * 0.5:
                        continue

                    diff_ratio = (w - t_w) / max(1.0, float(max_width))
                    cost = (diff_ratio * diff_ratio) * 10.0 + overflow_pen

                    word_count = j - i + 1
                    line_str = " ".join(words[i : j + 1])
                    if is_last and k >= 2:
                        if word_count == 1 and len(line_str) <= 5:
                            cost += 14.0
                        elif word_count == 1 and w < max_width * 0.32:
                            cost += 6.5

                    if not is_last:
                        last_w = words[j].strip(".,!?;:\"'()[]\u00a0").lower()
                        if last_w in _NO_DANGLING_END_WORDS:
                            cost += 3.2
                        if ln_idx == 0 and word_count == 1 and len(line_str) <= 4:
                            cost += 5.0

                    total = cost + next_cost
                    if total < best_cost:
                        best_cost = total
                        best_next = j + 1
                dp[ln_idx][i] = (best_cost, best_next)

        if dp[0][0][0] < INF * 0.5:
            final_score = dp[0][0][0] + (k - min_lines) * 1.3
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

    # Fallback greedy wrap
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
    target_lang: str = "fr",
    page_ref_line_h: Optional[float] = None,
    is_emphasized: bool = False,
    block_cx: Optional[int] = None,
    tone: str = "dialogue",
    bubble_kind: str = "bubble",
) -> Tuple[ImageFont.FreeTypeFont, List[str], int, int, float]:
    """
    Scanlation-grade font-size & balanced-wrapping solver:
    - Keeps dialogue body font size moderate & harmonious across the entire page (oversized bubbles
      preserve generous clean margins instead of blowing up text to 60px!)
    - Checks symmetric left/right clearance around the single unified center axis `block_cx`
      so every line centers cleanly without ever poking into asymmetric edges or spikes
    - Uses subtle horizontal micro-condensing (0.91x) only when a long translation sits in a tight bubble
    Returns (font, lines, line_step, start_y, scale_x).
    """
    avail_h = max(box_h, avail_y2 - avail_y1)
    eff_h = max(16, avail_h - 4)
    line_spacing_mult = 1.20 if is_rectangular else 1.18

    if spans:
        mid_lo = len(spans) // 4
        mid_hi = max(mid_lo + 1, len(spans) - mid_lo)
        if block_cx is not None:
            mid_widths = [
                max(int((r - l) * 0.78), 2 * min(block_cx - l, r - block_cx))
                for (l, r) in spans[mid_lo:mid_hi]
            ]
        else:
            mid_widths = [r - l for (l, r) in spans[mid_lo:mid_hi]]
        med_w = max(36, int(np.median(mid_widths)))
        if is_rectangular:
            eff_w = max(36, int(med_w * 0.90))
        else:
            aspect = med_w / max(1.0, float(avail_h))
            eff_w = (
                max(36, int(med_w * 0.84))
                if (oval_shape and 0.65 <= aspect <= 1.55 and len(text) <= 55)
                else max(36, int(med_w * 0.88))
            )
    else:
        med_w = max(36, box_w - 8)
        eff_w = med_w

    # Cap-height calibrated sizing:
    # FreeType `font.size` is ~1.4x larger than uppercase cap-height (cap_ratio ~ 0.68-0.73).
    # Converting `orig_line_h` via `orig_line_h / cap_ratio` preserves true 1:1 original visual size!
    cap_ratio, _ = _font_cap_metrics_ratio(str(font_path))
    raw_orig_h = max(14.0, float(orig_line_h or 24.0))
    equiv_orig_font = raw_orig_h / cap_ratio
    equiv_page_font = (
        (max(16.0, min(46.0, float(page_ref_line_h))) / cap_ratio)
        if (page_ref_line_h is not None and 12.0 <= page_ref_line_h <= 48.0)
        else None
    )

    word_count = len([w for w in text.split(" ") if w])

    if bubble_kind == "free_text":
        # On-panel artwork text (SFX, titles, floating captions): NEVER shrink artificially!
        # Match original visual height 1:1 (up to 140px).
        max_font = int(round(max(20.0, min(140.0, equiv_orig_font * 1.03))))
    elif tone == "whisper":
        base_f = min(equiv_orig_font * 0.92, equiv_page_font * 0.85) if equiv_page_font else equiv_orig_font * 0.92
        max_font = int(round(max(20.0, min(34.0, base_f))))
    elif tone == "shout" or is_emphasized:
        # Punchy shouts anchored to their real original height
        base_f = max(equiv_orig_font * 1.00, (equiv_page_font * 1.08) if equiv_page_font else 34.0)
        max_font = int(round(max(28.0, min(64.0, base_f))))
    elif is_rectangular or tone == "narration":
        # Rectangular narration boxes stay crisp, readable, and never smaller than standard dialogue!
        if equiv_page_font is not None:
            base_f = max(equiv_orig_font * 0.96, 0.55 * equiv_page_font + 0.45 * equiv_orig_font)
        else:
            base_f = equiv_orig_font * 0.98
        max_font = int(round(max(26.0, min(48.0, base_f))))
    else:
        # Speech / thought / radiant emotional bubbles:
        # Respect original size, stay harmonious with the page, AND never leave a short 1-3 word
        # utterance microscopic inside a huge spacious bubble (e.g. "VOILÀ." in a 580px circle)!
        if equiv_page_font is not None:
            base_f = 0.45 * equiv_page_font + 0.55 * equiv_orig_font
        else:
            base_f = equiv_orig_font
        # Comfortable presence inside spacious bubbles without bloating to the border
        min_dim = min(avail_h, med_w)
        spacious_floor = 0.0
        if min_dim >= 150:
            spacious_floor = min_dim * (0.15 if word_count <= 3 else 0.13)
        target_f = max(base_f * 0.94, spacious_floor)
        max_font = int(round(max(26.0, min(54.0, target_f))))

    min_font = 14

    def _search_for_scale(scale_x: float) -> Tuple[int, ImageFont.FreeTypeFont, List[str], int, int]:
        scaled_eff_w = int(eff_w / scale_x)
        b_size = min_font
        b_font = _load_font(font_path, min_font)
        b_lines = _wrap_text_balanced(
            draw, text, b_font, scaled_eff_w, oval_shape=oval_shape, target_lang=target_lang
        )
        _, b_cap_h = _measure_cap_metrics(draw, b_font)
        b_lh = max(14, int(round(b_cap_h * (1.46 if is_rectangular else 1.44))))
        b_real_h = (len(b_lines) - 1) * b_lh + b_cap_h
        b_sy = avail_y1 + max(0, (avail_h - b_real_h) // 2)

        lo, hi = min_font, max_font
        while lo <= hi:
            mid = (lo + hi) // 2
            font = _load_font(font_path, mid)
            lines = _wrap_text_balanced(
                draw, text, font, scaled_eff_w, oval_shape=oval_shape, target_lang=target_lang
            )
            _, cap_h = _measure_cap_metrics(draw, font)
            # Crisp uniform leading based on actual uppercase cap-height (room for French accents, zero gaps!)
            line_step = max(int(round(cap_h * (1.46 if is_rectangular else 1.44))), int(mid * 1.04))
            # True optical ink height (top of first line's caps to bottom of last line's caps) -> dead-center Y!
            real_block_h = (len(lines) - 1) * line_step + cap_h
            start_y = avail_y1 + max(0, (avail_h - real_block_h) // 2)

            fits_oval = True
            if spans and len(lines) > 0:
                span_h = max(1, avail_y2 - avail_y1)
                for idx, ln in enumerate(lines):
                    line_cy = start_y + idx * line_step + 0.5 * cap_h
                    frac = max(0.0, min(0.999, (line_cy - avail_y1) / span_h))
                    s_idx = int(frac * len(spans))
                    s_l, s_r = spans[s_idx]
                    if block_cx is not None:
                        # Symmetric clearance around unified center axis (with safe floor for slightly lopsided bubbles)
                        sym_w = 2 * min(block_cx - s_l, s_r - block_cx)
                        sym_slice_w = max(24, max(int((s_r - s_l) * 0.78), sym_w))
                    else:
                        sym_slice_w = max(24, s_r - s_l)
                    lw = _measure_width(draw, ln, font)
                    if (lw * scale_x) > sym_slice_w * 0.92:
                        fits_oval = False
                        break
            else:
                max_line_w = max((_measure_width(draw, ln, font) for ln in lines), default=0)
                if (max_line_w * scale_x) > eff_w:
                    fits_oval = False

            if fits_oval and real_block_h <= eff_h:
                b_size = mid
                b_font = font
                b_lines = lines
                b_lh = line_step
                b_sy = start_y
                lo = mid + 1
            else:
                hi = mid - 1
        return b_size, b_font, b_lines, b_lh, b_sy

    best_size, best_font, best_lines, best_lh, best_sy = _search_for_scale(1.0)
    best_scale_x = 1.0

    # If the translated text was squeezed small in a narrow bubble (e.g. long FR/DE in narrow JP oval),
    # try subtle horizontal micro-condensing (0.91x, like Photoshop typesetters!) to gain crispness!
    comfort_floor = max(18, int((page_ref_line_h or orig_line_h) * 0.95))
    if best_size < comfort_floor and best_size < max_font - 2:
        c_size, c_font, c_lines, c_lh, c_sy = _search_for_scale(0.91)
        if c_size >= best_size + 2:
            best_size, best_font, best_lines, best_lh, best_sy = c_size, c_font, c_lines, c_lh, c_sy
            best_scale_x = 0.91

    return best_font, best_lines, best_lh, best_sy, best_scale_x


def _render_bubble_patch_2x(
    base_img: Image.Image,
    placed: List[Tuple[int, int, int, int, str]],
    font_path: Path,
    font_size: int,
    text_rgb: Tuple[int, int, int],
    stroke_rgb: Optional[Tuple[int, int, int]],
    stroke_w: int,
    has_colored_glow: bool,
    shadow_rgb: Optional[Tuple[int, int, int]],
    grad_bottom_rgb: Optional[Tuple[int, int, int]],
    scale_x: float,
    angle_deg: float,
) -> None:
    """
    Render a single bubble's text onto a tight local 2x supersampled RGBA patch (< 1 MB transient RAM),
    applying crisp anti-aliased strokes, colored glow, drop shadow, vertical text gradient,
    horizontal micro-condensing, and smooth rotation before alpha-compositing onto base_img!
    """
    if not placed:
        return
    img_w, img_h = base_img.size

    pad = max(20, int(font_size * 0.65) + stroke_w * 3)
    min_x = min(p[0] for p in placed)
    min_y = min(p[1] for p in placed)
    max_x = max(p[0] + p[2] for p in placed)
    max_y = max(p[1] + p[3] for p in placed)

    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0
    pw = max(8, (max_x - min_x) + pad * 2)
    ph = max(8, (max_y - min_y) + pad * 2)

    # 2x supersampling for razor-sharp comic lettering, smooth strokes & clean rotated edges
    ss = 2
    font_2x = _load_font(font_path, font_size * ss)
    sw_2x = stroke_w * ss

    patch = Image.new("RGBA", (pw * ss, ph * ss), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(patch)
    ox = min_x - pad
    oy = min_y - pad

    # Constant cap-top optical Y offset ('HE') so uppercase lines center DEAD-MIDDLE vertically
    # and accented ('É', 'À') + unaccented lines keep 100% mathematically uniform leading!
    ref_y_corr_2x, _ = _measure_cap_metrics(pdraw, font_2x)

    # 1. Optional colored outer glow (computed at 1x resolution then smoothly upsampled to 2x:
    #    4x fewer convolution pixels with identical low-frequency Gaussian halo, while glyphs stay crisp 2x!)
    if has_colored_glow and stroke_rgb is not None:
        font_1x = _load_font(font_path, font_size)
        glow_1x = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow_1x)
        ref_y_corr_1x, _ = _measure_cap_metrics(gdraw, font_1x)
        glow_sw_1x = max(4, int(font_size * 0.14))
        for lx, ly, _, _, line in placed:
            gdraw.text(
                (lx - ox, ly - oy - ref_y_corr_1x),
                line,
                font=font_1x,
                fill=(*stroke_rgb, 255),
                stroke_width=glow_sw_1x,
                stroke_fill=(*stroke_rgb, 255),
            )
        wide_glow = glow_1x.filter(ImageFilter.GaussianBlur(radius=max(3.0, font_size * 0.11)))
        tight_glow = glow_1x.filter(ImageFilter.GaussianBlur(radius=1.5))
        glow_combined_1x = Image.alpha_composite(wide_glow, tight_glow)
        glow_2x = glow_combined_1x.resize((pw * ss, ph * ss), Image.Resampling.BILINEAR)
        patch = Image.alpha_composite(patch, glow_2x)
        pdraw = ImageDraw.Draw(patch)

    # 2. Optional directional drop shadow
    if shadow_rgb is not None:
        sh_layer = Image.new("RGBA", (pw * ss, ph * ss), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(sh_layer)
        sh_off = max(2, int(font_size * 0.08)) * ss
        for lx, ly, _, _, line in placed:
            sdraw.text(
                ((lx - ox) * ss + sh_off, (ly - oy) * ss - ref_y_corr_2x + sh_off),
                line,
                font=font_2x,
                fill=(*shadow_rgb, 185),
                stroke_width=sw_2x,
                stroke_fill=(*shadow_rgb, 185) if sw_2x > 0 else None,
            )
        sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=1.2 * ss))
        patch = Image.alpha_composite(patch, sh_layer)
        pdraw = ImageDraw.Draw(patch)

    # 3. Main crisp text (+ optional vertical gradient fill)
    if grad_bottom_rgb is not None:
        # Render stroke first onto patch, then composite vertical gradient masked by glyph fill
        if sw_2x > 0 and stroke_rgb is not None:
            for lx, ly, _, _, line in placed:
                pdraw.text(
                    ((lx - ox) * ss, (ly - oy) * ss - ref_y_corr_2x),
                    line,
                    font=font_2x,
                    fill=(*stroke_rgb, 255),
                    stroke_width=sw_2x,
                    stroke_fill=(*stroke_rgb, 255),
                )
        glyph_mask = Image.new("L", (pw * ss, ph * ss), 0)
        mdraw = ImageDraw.Draw(glyph_mask)
        for lx, ly, _, _, line in placed:
            mdraw.text(((lx - ox) * ss, (ly - oy) * ss - ref_y_corr_2x), line, font=font_2x, fill=255)
        ys_m = np.where(np.array(glyph_mask) > 0)[0]
        if ys_m.size > 0:
            y0_g, y1_g = int(np.min(ys_m)), max(int(np.min(ys_m)) + 1, int(np.max(ys_m)))
            t_col = np.clip((np.arange(ph * ss, dtype=np.float32) - y0_g) / (y1_g - y0_g), 0.0, 1.0)[:, None, None]
            top_c = np.array(text_rgb, dtype=np.float32)[None, None, :]
            bot_c = np.array(grad_bottom_rgb, dtype=np.float32)[None, None, :]
            grad_rgb = np.clip(top_c * (1.0 - t_col) + bot_c * t_col, 0, 255).astype(np.uint8)
            grad_rgb = np.broadcast_to(grad_rgb, (ph * ss, pw * ss, 3)).copy()
            grad_img = Image.fromarray(grad_rgb, mode="RGB").convert("RGBA")
            grad_img.putalpha(glyph_mask)
            patch = Image.alpha_composite(patch, grad_img)
    else:
        for lx, ly, _, _, line in placed:
            pdraw.text(
                ((lx - ox) * ss, (ly - oy) * ss - ref_y_corr_2x),
                line,
                font=font_2x,
                fill=(*text_rgb, 255),
                stroke_width=sw_2x,
                stroke_fill=(*stroke_rgb, 255) if (sw_2x > 0 and stroke_rgb) else None,
            )

    # 4. Downsample 2x -> 1x with subtle horizontal micro-condensing (scale_x)
    out_w = max(4, int(round(pw * scale_x)))
    out_h = ph
    patch_1x = patch.resize((out_w, out_h), Image.Resampling.LANCZOS)

    # 5. Optional tilt rotation (for angled floating text / tilted panels)
    if abs(angle_deg) >= 4.0:
        # PIL rotate uses counter-clockwise degrees; image y-down angle_deg is clockwise -> negate!
        patch_1x = patch_1x.rotate(-angle_deg, resample=Image.Resampling.BICUBIC, expand=True)

    # 6. Composite centered at original optical center (cx, cy) onto base_img
    paste_x = int(round(cx - patch_1x.width / 2.0))
    paste_y = int(round(cy - patch_1x.height / 2.0))

    # Clamp safely inside canvas bounds
    src_x1 = max(0, -paste_x)
    src_y1 = max(0, -paste_y)
    dst_x1 = max(0, paste_x)
    dst_y1 = max(0, paste_y)
    copy_w = min(patch_1x.width - src_x1, img_w - dst_x1)
    copy_h = min(patch_1x.height - src_y1, img_h - dst_y1)
    if copy_w <= 0 or copy_h <= 0:
        return

    cropped_patch = patch_1x.crop((src_x1, src_y1, src_x1 + copy_w, src_y1 + copy_h))
    bg_crop = base_img.crop((dst_x1, dst_y1, dst_x1 + copy_w, dst_y1 + copy_h)).convert("RGBA")
    comp = Image.alpha_composite(bg_crop, cropped_patch).convert("RGB")
    base_img.paste(comp, (dst_x1, dst_y1))


def render_translated_bubbles_onto_image(
    cleaned_rgb: np.ndarray,
    bubbles: List[TextBubble],
    target_lang: str = "fr",
) -> np.ndarray:
    """
    Render all translated bubbles directly onto the cleaned manga/webtoon page at native resolution
    using multilingual pro comic typography, distance-transform interior fitting, and 2x local supersampling.
    """
    if not bubbles:
        return cleaned_rgb.copy()

    base_img = Image.fromarray(cleaned_rgb)
    if base_img.mode != "RGB":
        base_img = base_img.convert("RGB")
    img_w, img_h = base_img.size
    measure_draw = ImageDraw.Draw(base_img)

    # Compute page-level reference dialogue line height for visual harmony across bubbles on the same page
    std_heights = [
        b.avg_line_h
        for b in bubbles
        if b.bubble_kind == "bubble"
        and (getattr(b, "tone", "dialogue") in ("dialogue", "thought", "narration"))
        and not b.is_shouting
        and 12.0 <= b.avg_line_h <= 48.0
    ]
    page_ref_line_h: Optional[float] = float(np.median(std_heights)) if len(std_heights) >= 2 else None
    lang_code = (target_lang or "fr").split("-")[0].lower()

    for bubble in bubbles:
        raw_tr = (bubble.translated_text or bubble.original_text or "").strip()
        if not raw_tr:
            continue

        font_path = _pick_font_path(bubble, target_lang=target_lang)
        clean_tr = _sanitize_text_for_font(raw_tr, font_path, target_lang=target_lang)
        # Consistent pro scanlation lettering: ALL Latin translations render cleanly in UPPERCASE
        # (eliminates jarring lowercase/UPPERCASE mismatches between adjacent speech bubbles!).
        if lang_code not in ("ja", "ko", "zh"):
            display_text = clean_tr.upper()
        else:
            display_text = clean_tr

        interior = _compute_bubble_interior(cleaned_rgb, bubble)
        if interior is not None:
            avail_y1, avail_y2, spans, is_rectangular, block_cx = interior
            oval_shape = not is_rectangular
        elif bubble.bubble_shape == "radiant" and bubble.parent_bubble_box is not None:
            # Open glowing starburst (e.g. golden aura): measure the ACTUAL bright white core pixels
            # inside parent_bubble_box so the block sits dead-center horizontally AND vertically!
            pbx1, pby1, pbx2, pby2 = bubble.parent_bubble_box
            pbx1, pby1 = max(0, pbx1), max(0, pby1)
            pbx2, pby2 = min(img_w, pbx2), min(img_h, pby2)
            pbw, pbh = max(40, pbx2 - pbx1), max(40, pby2 - pby1)
            # Expand slightly downward/outward to capture full white starburst core if pbox was tight
            ex_x1 = max(0, pbx1 - int(pbw * 0.08))
            ex_y1 = max(0, pby1 - int(pbh * 0.08))
            ex_x2 = min(img_w, pbx2 + int(pbw * 0.08))
            ex_y2 = min(img_h, pby2 + int(pbh * 0.08))
            core_roi = cleaned_rgb[ex_y1:ex_y2, ex_x1:ex_x2]
            white_px = (np.min(core_roi, axis=2) >= 242).astype(np.uint8)
            # Keep only the central connected white component containing the text center
            num_l, lbls, _, _ = cv2.connectedComponentsWithStats(white_px, connectivity=4)
            tcx_rel = max(0, min(core_roi.shape[1] - 1, (bubble.x + bubble.w // 2) - ex_x1))
            tcy_rel = max(0, min(core_roi.shape[0] - 1, (bubble.y + bubble.h // 2) - ex_y1))
            c_lbl = int(lbls[tcy_rel, tcx_rel]) if num_l > 1 else 0
            if c_lbl > 0:
                comp_mask = (lbls == c_lbl).astype(np.uint8) * 255
                dist_c = cv2.distanceTransform(comp_mask, cv2.DIST_L2, 5)
                max_dc = float(np.max(dist_c))
                # Inner calm core away from golden spike tips
                calm = (dist_c >= max(4.0, max_dc * 0.28)).astype(np.uint8)
                ys_c, xs_c = np.where(calm > 0)
                if ys_c.size >= 200:
                    wy1, wy2 = int(np.min(ys_c)) + ex_y1, int(np.max(ys_c)) + ex_y1
                    wx1, wx2 = int(np.min(xs_c)) + ex_x1, int(np.max(xs_c)) + ex_x1
                    avail_y1 = wy1 + max(10, int((wy2 - wy1) * 0.06))
                    avail_y2 = wy2 - max(10, int((wy2 - wy1) * 0.06))
                    core_l = wx1 + max(10, int((wx2 - wx1) * 0.06))
                    core_r = wx2 - max(10, int((wx2 - wx1) * 0.06))
                    block_cx = int(round(float(np.mean(xs_c)) + ex_x1))
                    spans = [(core_l, core_r)] * 9
                else:
                    mx, my = int(pbw * 0.20), int(pbh * 0.20)
                    avail_y1, avail_y2 = pby1 + my, pby2 - my
                    spans = [(pbx1 + mx, pbx2 - mx)] * 9
                    block_cx = (pbx1 + pbx2) // 2
            else:
                mx, my = int(pbw * 0.20), int(pbh * 0.20)
                avail_y1, avail_y2 = pby1 + my, pby2 - my
                spans = [(pbx1 + mx, pbx2 - mx)] * 9
                block_cx = (pbx1 + pbx2) // 2
            is_rectangular = False
            oval_shape = True
        elif bubble.bubble_kind == "bubble" and bubble.parent_bubble_box is not None and not getattr(bubble, "is_partitioned_lobe", False):
            # Textured / speedline / dark semi-transparent special speech bubble where flood-fill was
            # properly rejected: build a clean centered oval safe-zone inside parent_bubble_box
            # (guaranteed >= original text box) so text stays full-size and dead-center!
            pbx1, pby1, pbx2, pby2 = bubble.parent_bubble_box
            pbx1, pby1 = max(0, pbx1), max(0, pby1)
            pbx2, pby2 = min(img_w, pbx2), min(img_h, pby2)
            pbw, pbh = max(40, pbx2 - pbx1), max(40, pby2 - pby1)
            mx = max(14, int(pbw * 0.16))
            my = max(14, int(pbh * 0.16))
            core_l = min(bubble.x, pbx1 + mx)
            core_r = max(bubble.x + bubble.w, pbx2 - mx)
            avail_y1 = min(bubble.y, pby1 + my)
            avail_y2 = max(bubble.y + bubble.h, pby2 - my)
            # Keep block centered at the bubble's optical midpoint (clamped gently toward original text)
            p_cx = (pbx1 + pbx2) // 2
            t_cx = bubble.x + bubble.w // 2
            block_cx = p_cx if abs(p_cx - t_cx) <= int(pbw * 0.22) else int(round(0.6 * p_cx + 0.4 * t_cx))
            spans = [(core_l, core_r)] * 9
            is_rectangular = False
            oval_shape = True
        else:
            avail_y1, avail_y2, spans, is_rectangular, block_cx = bubble.y, bubble.y + bubble.h, None, False, None
            oval_shape = False

        tone = (getattr(bubble, "tone", None) or "dialogue").lower()
        is_emphasized = bool(bubble.is_shouting or tone == "shout" or bubble.bubble_kind == "free_text")

        font, lines, line_step, start_y, scale_x = _fit_bubble_layout(
            measure_draw,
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
            target_lang=target_lang,
            page_ref_line_h=page_ref_line_h,
            is_emphasized=is_emphasized,
            block_cx=block_cx,
            tone=tone,
            bubble_kind=bubble.bubble_kind,
        )
        if not lines:
            continue

        text_rgb = _hex_to_rgb(bubble.text_color, (20, 20, 24))
        bg_rgb = _hex_to_rgb(bubble.bg_color, (255, 255, 255))
        stroke_rgb = _hex_to_rgb(bubble.stroke_color) if bubble.stroke_color else None
        shadow_rgb = _hex_to_rgb(bubble.shadow_color) if getattr(bubble, "shadow_color", None) else None
        grad_bottom_rgb = (
            _hex_to_rgb(bubble.gradient_bottom_color)
            if getattr(bubble, "gradient_bottom_color", None)
            else None
        )

        bg_lum = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
        text_lum = 0.299 * text_rgb[0] + 0.587 * text_rgb[1] + 0.114 * text_rgb[2]

        # Readability guard: on light/white speech bubbles, keep text crisp and dark enough to read cleanly
        if bg_lum >= 180 and text_lum > 155 and not bubble.is_complex_bg:
            text_rgb = (22, 22, 26)
            text_lum = 22.4

        # Safety guard: NEVER draw a stroke of the same color as the text (prevents bloated letters!)
        if stroke_rgb is not None:
            rgb_dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(text_rgb, stroke_rgb)))
            if rgb_dist < 55.0:
                stroke_rgb = None

        # Colored outer glow works on BOTH dark AND medium-tone panels (not artificially blocked at bg_lum >= 95!)
        has_colored_glow = bool(
            stroke_rgb
            and _is_saturated_color(stroke_rgb)
            and bg_lum < 150
            and text_lum > 155
        )

        # Proportional stroke width: NEVER draw a muddy outline on dark/colored text over a clean
        # light/white speech bubble (fixes bloated brown lettering like "LA DETTE VOUS EST DUE."!).
        stroke_w = 0
        if has_colored_glow and stroke_rgb:
            stroke_w = max(1, min(3, int(font.size * 0.06)))
        elif (bubble.is_complex_bg or bubble.bubble_kind == "free_text") and stroke_rgb:
            if bg_lum < 70 and text_lum > 180:
                stroke_w = max(1, min(3, int(font.size * 0.06)))
            else:
                stroke_w = max(2, min(6, int(font.size * 0.10)))

        placed: List[Tuple[int, int, int, int, str]] = []
        span_h = max(1, avail_y2 - avail_y1)
        # Single unified horizontal center axis for every line in the bubble (pro scanlation centering!)
        unified_cx = block_cx if block_cx is not None else (bubble.x + bubble.w // 2)
        for idx, line in enumerate(lines):
            lw, lh = _measure_text(measure_draw, line, font)
            ly = start_y + idx * line_step

            if bubble.align == "left":
                lx = bubble.x + 2
            elif bubble.align == "right":
                lx = bubble.x + bubble.w - lw - 2
            else:
                # Strictly preserve single unified center axis across ALL lines (no per-line staircase jumps!)
                lx = int(round(unified_cx - lw / 2.0))

            lx = max(2, min(img_w - lw - 2, lx))
            ly = max(2, min(img_h - lh - 2, ly))
            placed.append((lx, ly, lw, lh, line))

        angle_deg = float(getattr(bubble, "angle_deg", 0.0) or 0.0)
        needs_2x_patch = bool(
            abs(angle_deg) >= 4.0
            or scale_x < 0.99
            or has_colored_glow
            or shadow_rgb is not None
            or grad_bottom_rgb is not None
            or stroke_w > 0
        )
        if needs_2x_patch:
            _render_bubble_patch_2x(
                base_img=base_img,
                placed=placed,
                font_path=font_path,
                font_size=font.size,
                text_rgb=text_rgb,
                stroke_rgb=stroke_rgb,
                stroke_w=stroke_w,
                has_colored_glow=has_colored_glow,
                shadow_rgb=shadow_rgb,
                grad_bottom_rgb=grad_bottom_rgb,
                scale_x=scale_x,
                angle_deg=angle_deg,
            )
            measure_draw = ImageDraw.Draw(base_img)
        else:
            # Fast native 1x path (~5x faster, 0 transient RGBA patch!) with constant cap-top offset
            ref_y_corr_1x, _ = _measure_cap_metrics(measure_draw, font)
            for lx, ly, _, _, line in placed:
                measure_draw.text((lx, ly - ref_y_corr_1x), line, font=font, fill=text_rgb)

    return np.array(base_img)
