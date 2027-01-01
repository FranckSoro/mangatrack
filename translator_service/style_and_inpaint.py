"""
Zero-AI pixel-level style extraction (text color, background color, stroke),
speech-bubble spatial grouping, and interior contour geometry.
Re-exports `OCRLine`, `TextBubble`, `clean_bubbles_inpaint`, and image codecs for backward compatibility.
"""
from __future__ import annotations

import math
import re
from typing import List, Optional, Tuple

import cv2
import numpy as np

from .image_models import (
    OCRLine,
    TextBubble,
    _color_distance,
    _is_vivid_color_hex,
    _luminance,
    _rgb_to_hex,
    decode_image_bytes,
    encode_image_data_uri,
    raw_bytes_to_data_uri,
)


def extract_region_colors(
    img_rgb: np.ndarray,
    x: int,
    y: int,
    w: int,
    h: int,
    avg_line_h: float = 28.0,
    is_free_text: bool = False,
) -> Tuple[str, str, Optional[str], bool, int]:
    """
    Pure OpenCV/NumPy pixel analysis (no AI):
    Returns (text_color_hex, bg_color_hex, stroke_color_hex, is_complex_bg, font_weight).
    Uses Distance Transform on foreground ink mask to measure actual glyph stroke thickness
    (400 = regular/thin caption, 700 = standard comic dialogue, 800 = heavy bold/title).
    """
    img_h, img_w = img_rgb.shape[:2]
    x1 = max(0, x)
    y1 = max(0, y)
    x2 = min(img_w, x + w)
    y2 = min(img_h, y + h)

    if x2 <= x1 + 2 or y2 <= y1 + 2:
        return "#111111", "#FFFFFF", None, False, 700

    roi = img_rgb[y1:y2, x1:x2]

    # Sample a thin ring just outside the text box to estimate background color
    pad = max(3, min(10, int(min(w, h) * 0.15)))
    ox1 = max(0, x1 - pad)
    oy1 = max(0, y1 - pad)
    ox2 = min(img_w, x2 + pad)
    oy2 = min(img_h, y2 + pad)

    outer = img_rgb[oy1:oy2, ox1:ox2]
    mask_border = np.ones((oy2 - oy1, ox2 - ox1), dtype=bool)
    mask_border[(y1 - oy1):(y2 - oy1), (x1 - ox1):(x2 - ox1)] = False
    border_pixels = outer[mask_border]

    if border_pixels.size < 12:
        # Fallback to edges of ROI itself
        border_pixels = np.concatenate(
            [roi[0, :], roi[-1, :], roi[:, 0], roi[:, -1]], axis=0
        )

    bg_median = np.median(border_pixels, axis=0)
    bg_lum_check = _luminance(bg_median)
    # Robust uniformity check: use 70th-percentile distance from median so a few stray border pixels
    # touching an adjacent text line or bubble outline do NOT falsely flag a pure white bubble as complex!
    # For free_text on artwork OR dark shaded/textured bubbles (e.g. purple streaks, dark radial gradients),
    # use stricter thresholds so LaMa neural inpainting preserves textures instead of flat black boxes!
    border_dists = np.linalg.norm(border_pixels.astype(np.float32) - bg_median.astype(np.float32), axis=1)
    border_std = float(np.mean(np.std(border_pixels.astype(np.float32), axis=0)))
    if is_free_text:
        uniform_ratio = float(np.mean(border_dists < 14.0))
        is_complex_bg = (uniform_ratio < 0.85) or (border_std > 9.5)
    elif bg_lum_check < 80.0:
        uniform_ratio = float(np.mean(border_dists < 11.0))
        is_complex_bg = (uniform_ratio < 0.80) or (border_std > 6.5)
    else:
        uniform_ratio = float(np.mean(border_dists < 28.0))
        is_complex_bg = uniform_ratio < 0.65

    # Distance of every pixel in ROI from the background color
    roi_f = roi.astype(np.float32)
    dists = np.linalg.norm(roi_f - bg_median.astype(np.float32), axis=2)

    # Dynamic threshold to isolate foreground text pixels
    dist_p85 = float(np.percentile(dists, 85))
    threshold = max(35.0, dist_p85 * 0.72)
    fg_mask = dists >= threshold
    fg_ratio = float(np.mean(fg_mask))

    if np.count_nonzero(fg_mask) < 8:
        # Low contrast fallback: pick darkest or brightest pixels opposite to background
        bg_lum = _luminance(bg_median)
        text_rgb = (245, 245, 245) if bg_lum < 128 else (17, 17, 17)
        stroke_hex = "#111111" if bg_lum < 128 and is_complex_bg else ("#FFFFFF" if is_complex_bg else None)
        return _rgb_to_hex(text_rgb), _rgb_to_hex(tuple(bg_median)), stroke_hex, is_complex_bg, 400

    fg_pixels = roi[fg_mask]

    # Use K-means (k=2) on foreground pixels if there are enough samples,
    # to separate core glyph color from anti-aliased edge / outline color!
    if len(fg_pixels) >= 30:
        sample = fg_pixels
        if len(sample) > 1500:
            idx = np.linspace(0, len(sample) - 1, 1500, dtype=int)
            sample = sample[idx]
        sample_f = sample.astype(np.float32)
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0)
        _, labels, centers = cv2.kmeans(sample_f, 2, None, criteria, 3, cv2.KMEANS_PP_CENTERS)

        # Pick the cluster that is either more saturated (colored text like red/blue!)
        # or further from background if achromatic.
        def _cluster_score(center: np.ndarray, count_ratio: float) -> float:
            c_min, c_max = float(np.min(center)), float(np.max(center))
            saturation = (c_max - c_min) / (c_max + 1e-5)
            dist_bg = _color_distance(center, bg_median)
            # Strongly favor genuinely colored ink (red, blue, yellow, etc.) if at least 12% of fg
            if saturation > 0.35 and count_ratio >= 0.12 and dist_bg > 45:
                return dist_bg + saturation * 160.0
            return dist_bg * (0.6 + 0.4 * count_ratio)

        counts = [float(np.mean(labels == 0)), float(np.mean(labels == 1))]
        s0 = _cluster_score(centers[0], counts[0])
        s1 = _cluster_score(centers[1], counts[1])
        text_center = centers[0] if s0 >= s1 else centers[1]
        other_center = centers[1] if s0 >= s1 else centers[0]

        # Detect crisp outline/glow:
        # 1) ALWAYS preserve vivid colored glows (e.g. blood-red glow on horror text), even on solid black panels!
        # 2) On complex/textured backgrounds, also preserve black/white readability strokes — ALWAYS contrasting
        #    with text_center (NEVER white stroke on white text, which causes fat bloated letters!).
        stroke_hex = None
        if _color_distance(text_center, other_center) > 55:
            o_min, o_max = float(np.min(other_center)), float(np.max(other_center))
            o_sat = (o_max - o_min) / (o_max + 1e-5)
            if o_sat > 0.35 and o_max > 75:
                stroke_hex = _rgb_to_hex(tuple(other_center))
            elif is_complex_bg and _color_distance(text_center, other_center) > 65:
                stroke_hex = "#111111" if _luminance(text_center) > 135 else "#FFFFFF"

        # If the winning cluster is colored (e.g. red shouting text with dark edges),
        # pick the vivid core glyph pixels (high saturation + bright channel) so red stays red!
        c_min_w, c_max_w = float(np.min(text_center)), float(np.max(text_center))
        if (c_max_w - c_min_w) / (c_max_w + 1e-5) > 0.28:
            win_idx = 0 if s0 >= s1 else 1
            win_pixels = sample_f[labels.ravel() == win_idx]
            if len(win_pixels) >= 10:
                p_min = np.min(win_pixels, axis=1)
                p_max = np.max(win_pixels, axis=1)
                sats = (p_max - p_min) / (p_max + 1e-5)
                # Exclude near-white anti-aliased fringe (<235) and dark outline pixels (<75th pct brightness)
                vivid_mask = (
                    (sats >= np.percentile(sats, 60))
                    & (p_max >= np.percentile(p_max, 78))
                    & (p_max <= 235)
                )
                if np.any(vivid_mask):
                    text_center = np.median(win_pixels[vivid_mask], axis=0)
    else:
        text_center = np.median(fg_pixels, axis=0)
        stroke_hex = None

    # Snap near-black and near-white to crisp readable values (eliminates JPEG tint/gray noise),
    # while keeping genuinely vivid colors (red, blue, gold, violet, green) intact!
    c_min, c_max = float(np.min(text_center)), float(np.max(text_center))
    sat = (c_max - c_min) / (c_max + 1e-5)
    lum = _luminance(text_center)
    if (sat < 0.28 and lum < 72) or c_max < 58:
        text_center = np.array([18, 18, 22], dtype=np.float32)
    elif sat < 0.22 and lum > 212:
        text_center = np.array([255, 255, 255], dtype=np.float32)

    # Direct halo-ring scan around foreground glyphs to catch vivid colored glows
    # (e.g. blood-red outer glow around bright white text on a pitch-black panel!)
    fg_u8 = fg_mask.astype(np.uint8)
    if stroke_hex is None or stroke_hex in ("#111111", "#FFFFFF"):
        k_halo = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        halo_mask = (cv2.dilate(fg_u8, k_halo, iterations=1) > 0) & (~fg_mask)
        if np.count_nonzero(halo_mask) >= 20:
            halo_px = roi_f[halo_mask]
            h_min = np.min(halo_px, axis=1)
            h_max = np.max(halo_px, axis=1)
            h_sat = (h_max - h_min) / (h_max + 1e-5)
            h_dist_bg = np.linalg.norm(halo_px - bg_median.astype(np.float32), axis=1)
            vivid_halo = halo_px[(h_sat > 0.42) & (h_max > 75.0) & (h_dist_bg > 45.0)]
            if len(vivid_halo) >= max(16, int(len(halo_px) * 0.14)):
                glow_rgb = np.median(vivid_halo, axis=0)
                # Boost glow vibrancy slightly so blurred halo reads clearly
                stroke_hex = _rgb_to_hex(tuple(glow_rgb))

    # Guarantee readable stroke on complex/textured backgrounds, and NEVER keep a muddy colored
    # fringe stroke on normal dark text inside a clean white/cream speech bubble!
    if is_complex_bg and not stroke_hex:
        stroke_hex = "#111111" if _luminance(text_center) > 135 else "#FFFFFF"
    elif (not is_complex_bg) and bg_lum_check >= 165.0 and _luminance(text_center) < 185.0:
        stroke_hex = None

    # Measure true glyph stroke thickness via Euclidean Distance Transform (not fragile fg_ratio!)
    dist_map = cv2.distanceTransform(fg_u8, cv2.DIST_L2, 3)
    nonzero_d = dist_map[fg_u8 > 0]
    if nonzero_d.size > 0:
        stroke_px = float(np.percentile(nonzero_d, 85)) * 2.0
        stroke_ratio = stroke_px / max(12.0, float(avg_line_h))
    else:
        stroke_ratio = 0.10

    if stroke_ratio < 0.082:
        font_weight = 400  # Thin / regular caption or footnote
    elif stroke_ratio >= 0.155 or (sat > 0.45 and _color_distance(text_center, bg_median) > 85):
        font_weight = 800  # Heavy bold / emphasis / title
    else:
        font_weight = 700  # Standard comic dialogue bold

    return (
        _rgb_to_hex(tuple(text_center)),
        _rgb_to_hex(tuple(bg_median)),
        stroke_hex,
        is_complex_bg,
        font_weight,
    )


def _should_merge_lines(a: OCRLine, b: OCRLine) -> bool:
    """Decide whether two OCR lines belong to the same speech bubble."""
    # Never merge drastically different orientations
    if a.is_vertical != b.is_vertical:
        return False

    if not a.is_vertical:
        # Horizontal text (English, Korean webtoons, French, horizontal JP)
        avg_h = max(12.0, (a.h + b.h) / 2.0)
        # Never merge a big title with a smaller subtitle (strict 1.45x height ratio!)
        if max(a.h, b.h) / max(1.0, min(a.h, b.h)) > 1.45:
            return False

        # Vertical gap between bottom of upper box and top of lower box
        top, bot = (a, b) if a.y <= b.y else (b, a)
        v_gap = bot.y - (top.y + top.h)
        if v_gap > avg_h * 1.15:
            return False

        # Horizontal overlap or close center alignment
        left_max = max(a.x, b.x)
        right_min = min(a.x + a.w, b.x + b.w)
        h_overlap = right_min - left_max
        min_w = max(1.0, min(a.w, b.w))

        center_a = a.x + a.w / 2.0
        center_b = b.x + b.w / 2.0
        max_w = max(a.w, b.w)

        if h_overlap > -avg_h * 0.6 and (h_overlap / min_w > 0.15 or abs(center_a - center_b) < max_w * 0.65):
            return True
        return False
    else:
        # Vertical manga text (Japanese / traditional Chinese) — columns sit side-by-side
        avg_w = max(12.0, (a.w + b.w) / 2.0)
        if max(a.w, b.w) / max(1.0, min(a.w, b.w)) > 2.3:
            return False
        left, right = (a, b) if a.x <= b.x else (b, a)
        h_gap = right.x - (left.x + left.w)
        if h_gap > avg_w * 1.25:
            return False
        v_overlap = min(a.y + a.h, b.y + b.h) - max(a.y, b.y)
        return v_overlap > -avg_w * 0.6


def _join_lines_naturally(lines: List[OCRLine], is_vertical: bool) -> str:
    """Join OCR lines inside a speech bubble into a coherent sentence."""
    if is_vertical:
        # Japanese vertical manga reads right-to-left across columns
        ordered = sorted(lines, key=lambda l: (-l.x, l.y))
        return "".join(l.text.strip() for l in ordered if l.text.strip())

    # Horizontal text reads top-to-bottom, left-to-right
    ordered = sorted(lines, key=lambda l: (l.y, l.x))
    parts: List[str] = []
    for line in ordered:
        t = line.text.strip()
        if not t:
            continue
        if parts and parts[-1].endswith("-") and not parts[-1].endswith("--"):
            # Rejoin hyphenated word split across two lines in a narrow bubble
            parts[-1] = parts[-1][:-1] + t
        else:
            parts.append(t)
    return " ".join(parts)


def _detect_block_alignment(grp: List[OCRLine]) -> str:
    """Detect true original text alignment ('left', 'center', or 'right') from OCR line geometry."""
    if len(grp) < 2:
        return "center"

    lefts = [float(l.x) for l in grp]
    rights = [float(l.x + l.w) for l in grp]
    centers = [float(l.x + l.w / 2.0) for l in grp]
    widths = [float(l.w) for l in grp]

    # Only distinguish alignment when lines meaningfully differ in width
    if (max(widths) - min(widths)) < 22.0:
        return "center"

    left_spread = float(np.std(lefts))
    right_spread = float(np.std(rights))
    center_spread = float(np.std(centers))

    if left_spread < 16.0 and left_spread < center_spread * 0.65:
        return "left"
    if right_spread < 16.0 and right_spread < center_spread * 0.65:
        return "right"
    return "center"


def _line_region_overlap_ratio(line: OCRLine, reg) -> float:
    """Fraction of an OCRLine's area falling inside a ComicRegion."""
    ix1 = max(line.x, reg.x1)
    iy1 = max(line.y, reg.y1)
    ix2 = min(line.x + line.w, reg.x2)
    iy2 = min(line.y + line.h, reg.y2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    return inter / max(1.0, float(line.w * line.h))


def group_lines_into_bubbles(
    img_rgb: np.ndarray,
    lines: List[OCRLine],
    comic_regions: Optional[list] = None,
) -> List[TextBubble]:
    """
    Cluster raw OCR lines into speech bubbles (guided by RT-DETR comic_regions when available!)
    and extract visual style for each bubble.
    """
    if not lines:
        return []

    # When RT-DETR comic-text-and-bubble-detector ran, use it to:
    # 1. Discard stray artwork OCR hallucinations outside ALL comic bubbles/text zones (eliminates F1, K, 花!)
    # 2. Tag each line with its exact parent bubble/text_free region so grouping & bubble_kind are rock-solid!
    line_region_id: List[Optional[int]] = [None] * len(lines)
    line_region_kind: List[str] = ["bubble"] * len(lines)

    if comic_regions is not None:
        bubble_regs = [r for r in comic_regions if r.kind in ("text_bubble", "bubble")]
        free_regs = [r for r in comic_regions if r.kind == "text_free"]
        # Prioritize tighter text_bubble over outer bubble, then text_free
        ordered_regs = (
            [r for r in comic_regions if r.kind == "text_bubble"]
            + [r for r in comic_regions if r.kind == "bubble"]
            + free_regs
        )

        filtered_lines: List[OCRLine] = []
        filtered_reg_ids: List[Optional[int]] = []
        filtered_reg_kinds: List[str] = []

        # Keep fallback high-confidence multi-word lines discovered on dark/black narration bands
        # even if RT-DETR missed that dramatic full-width panel!
        for line in lines:
            best_idx = None
            best_kind = None
            best_ov = 0.0
            for r_idx, reg in enumerate(ordered_regs):
                ov = _line_region_overlap_ratio(line, reg)
                if ov > best_ov:
                    best_ov = ov
                    best_idx = r_idx
                    best_kind = "bubble" if reg.kind in ("bubble", "text_bubble") else "free_text"
            if best_ov >= 0.35 and best_idx is not None and best_kind is not None:
                filtered_lines.append(line)
                filtered_reg_ids.append(best_idx)
                filtered_reg_kinds.append(best_kind)
            elif (line.confidence >= 0.78 and len(line.text.strip()) >= 5) or (
                line.confidence >= 0.72
                and len(line.text.strip()) >= 3
                and (line.y < 280 or (line.y + line.h) > img_rgb.shape[0] - 280)
            ):
                # High-confidence text missed by RT-DETR (dark narration panel OR half-cut speech bubble on a strip seam)
                # Detect if it sits inside a bright white bubble interior vs complex artwork!
                sy1 = max(0, line.y - 8)
                sy2 = min(img_rgb.shape[0], line.y + line.h + 8)
                sx1 = max(0, line.x - 8)
                sx2 = min(img_rgb.shape[1], line.x + line.w + 8)
                patch = img_rgb[sy1:sy2, sx1:sx2]
                is_white_interior = bool(patch.size > 0 and float(np.mean(np.min(patch, axis=2) > 220)) >= 0.50)
                filtered_lines.append(line)
                filtered_reg_ids.append(None)
                filtered_reg_kinds.append("bubble" if is_white_interior else "free_text")

        lines = filtered_lines
        line_region_id = filtered_reg_ids
        line_region_kind = filtered_reg_kinds

    if not lines:
        return []

    n = len(lines)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    # Map each line to its enclosing outer RT-DETR `bubble` (if any), so emphasized words in larger font
    # inside the EXACT SAME speech bubble (e.g. "THERE'S DARKNESS WITHIN MY" + huge "MANA.") NEVER split!
    outer_bubble_id: List[Optional[int]] = [None] * n
    if comic_regions is not None:
        outer_bubbles = [r for r in comic_regions if r.kind == "bubble"]
        for i in range(n):
            lcx = lines[i].x + lines[i].w / 2.0
            lcy = lines[i].y + lines[i].h / 2.0
            for b_i, breg in enumerate(outer_bubbles):
                if breg.x1 <= lcx <= breg.x2 and breg.y1 <= lcy <= breg.y2:
                    outer_bubble_id[i] = b_i
                    break

    for i in range(n):
        for j in range(i + 1, n):
            ri = ordered_regs[line_region_id[i]] if (comic_regions is not None and line_region_id[i] is not None) else None
            rj = ordered_regs[line_region_id[j]] if (comic_regions is not None and line_region_id[j] is not None) else None

            # 0) Connected figure-8 / double speech bubbles:
            # If RT-DETR detected TWO distinct `text_bubble` boxes that do NOT strongly overlap,
            # NEVER merge them into one giant blob even if they sit inside the same outer figure-8 `bubble`!
            if (
                ri is not None
                and rj is not None
                and ri.kind == "text_bubble"
                and rj.kind == "text_bubble"
                and line_region_id[i] != line_region_id[j]
            ):
                ix1 = max(ri.x1, rj.x1)
                iy1 = max(ri.y1, rj.y1)
                ix2 = min(ri.x2, rj.x2)
                iy2 = min(ri.y2, rj.y2)
                inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
                min_a = max(1, min(ri.w * ri.h, rj.w * rj.h))
                if (inter / min_a) < 0.45:
                    continue

            # 1) Same tight RT-DETR text_bubble -> always group together (even with emphasized font size)
            if (
                ri is not None
                and ri.kind == "text_bubble"
                and line_region_id[i] == line_region_id[j]
            ):
                union(i, j)
                continue

            # 1b) Same enclosing outer `bubble` -> merge ONLY if lines belong to the same stacked text column
            # (preserves emphasized words like "MANA." inside 1 bubble, while keeping separate lobes of a figure-8 bubble apart!)
            if outer_bubble_id[i] is not None and outer_bubble_id[i] == outer_bubble_id[j]:
                a, b = lines[i], lines[j]
                top_l, bot_l = (a, b) if a.y <= b.y else (b, a)
                v_gap = bot_l.y - (top_l.y + top_l.h)
                max_h = max(a.h, b.h, 12)
                cx_a = a.x + a.w / 2.0
                cx_b = b.x + b.w / 2.0
                horiz_ov = min(a.x + a.w, b.x + b.w) - max(a.x, b.x)
                same_column = (horiz_ov > 0) or (abs(cx_a - cx_b) <= max(a.w, b.w) * 0.55)
                if v_gap <= max_h * 2.1 and same_column:
                    union(i, j)
                    continue

            # 2) Outside a single confirmed bubble, never merge lines with dramatically different heights (title vs subtitle!)
            h_ratio = max(lines[i].h, lines[j].h) / max(1.0, min(lines[i].h, lines[j].h))
            if h_ratio > 1.55:
                continue

            # 3) Never merge across two genuinely distinct (non-overlapping) speech bubbles.
            # Note: a `text_bubble` and its own enclosing `bubble` overlap strongly and belong to the SAME bubble!
            if (
                ri is not None
                and rj is not None
                and line_region_id[i] != line_region_id[j]
                and line_region_kind[i] == "bubble"
                and line_region_kind[j] == "bubble"
            ):
                regs_overlap = (min(ri.x2, rj.x2) > max(ri.x1, rj.x1)) and (min(ri.y2, rj.y2) > max(ri.y1, rj.y1))
                if not regs_overlap:
                    continue
            if _should_merge_lines(lines[i], lines[j]):
                union(i, j)

    groups: dict[int, List[int]] = {}
    for idx in range(n):
        root = find(idx)
        groups.setdefault(root, []).append(idx)

    img_h, img_w = img_rgb.shape[:2]
    bubbles: List[TextBubble] = []

    def _group_sort_key(idxs: List[int]) -> Tuple[int, int]:
        min_y = min(lines[k].y for k in idxs)
        min_x = min(lines[k].x for k in idxs)
        return (min_y // 80, min_x)

    for b_idx, idxs in enumerate(sorted(groups.values(), key=_group_sort_key), start=1):
        grp = [lines[k] for k in idxs]
        x1 = min(l.x for l in grp)
        y1 = min(l.y for l in grp)
        x2 = max(l.x + l.w for l in grp)
        y2 = max(l.y + l.h for l in grp)

        is_vertical = sum(1 for l in grp if l.is_vertical) > len(grp) / 2
        text = _join_lines_naturally(grp, is_vertical)
        if not text or len(text.strip()) < 1:
            continue

        bubble_kind = (
            "bubble"
            if sum(1 for k in idxs if line_region_kind[k] == "bubble") >= len(idxs) / 2
            else "free_text"
        )

        avg_line_h = sum(l.h for l in grp) / len(grp)
        # Confirmed speech bubbles ALWAYS center dialogue cleanly inside the bubble contour
        # (prevents 2 OCR lines with coincidentally similar left X from disabling oval bubble fitting!)
        align = "center" if bubble_kind == "bubble" else _detect_block_alignment(grp)

        text_color, bg_color, stroke_color, is_complex_bg, font_weight = extract_region_colors(
            img_rgb,
            x1,
            y1,
            max(1, x2 - x1),
            max(1, y2 - y1),
            avg_line_h=avg_line_h,
            is_free_text=(bubble_kind == "free_text"),
        )
        is_bold = font_weight >= 700

        # If RT-DETR confirmed this is a speech bubble AND its interior is predominantly bright white
        # (e.g. spiky/jagged white shouting bubble whose outer spikes fooled border check),
        # keep it crisp white instead of running grey LaMa smudges!
        if bubble_kind == "bubble" and is_complex_bg:
            roi_check = img_rgb[max(0, y1):min(img_h, y2), max(0, x1):min(img_w, x2)]
            if roi_check.size > 0:
                bright_white_ratio = float(np.mean(np.min(roi_check, axis=2) > 215))
                if bright_white_ratio >= 0.42:
                    is_complex_bg = False
                    bg_color = "#ffffff"
                    stroke_color = None

        # Anchor box STRICTLY to original text geometry without sideways shift!
        # - Centered blocks expand SYMMETRICALLY (center cx, cy stays locked!)
        # - Left-aligned blocks lock left edge x1 (zero left drift!)
        # - Right-aligned blocks lock right edge x2 (zero right drift!)
        bx1, by1, bx2, by2 = x1, y1, x2, y2
        if not is_complex_bg:
            bg_arr = np.array([int(bg_color[i : i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
            max_exp_x = min(8, max(3, int((x2 - x1) * 0.05)))
            max_exp_y = min(8, max(3, int((y2 - y1) * 0.06)))

            exp_l = 0
            for step_i in range(1, max_exp_x + 1):
                if x1 - step_i <= 8:
                    break
                strip = img_rgb[y1:y2, x1 - step_i - 5 : x1 - step_i + 1].astype(np.float32)
                if float(np.mean(np.linalg.norm(strip - bg_arr, axis=2) < 30.0)) > 0.94:
                    exp_l = step_i
                else:
                    break

            exp_r = 0
            for step_i in range(1, max_exp_x + 1):
                if x2 + step_i >= img_w - 8:
                    break
                strip = img_rgb[y1:y2, x2 + step_i - 1 : x2 + step_i + 5].astype(np.float32)
                if float(np.mean(np.linalg.norm(strip - bg_arr, axis=2) < 30.0)) > 0.94:
                    exp_r = step_i
                else:
                    break

            exp_t = 0
            for step_i in range(1, max_exp_y + 1):
                if y1 - step_i <= 8:
                    break
                strip = img_rgb[y1 - step_i - 5 : y1 - step_i + 1, x1:x2].astype(np.float32)
                if float(np.mean(np.linalg.norm(strip - bg_arr, axis=2) < 30.0)) > 0.94:
                    exp_t = step_i
                else:
                    break

            exp_b = 0
            for step_i in range(1, max_exp_y + 1):
                if y2 + step_i >= img_h - 8:
                    break
                strip = img_rgb[y2 + step_i - 1 : y2 + step_i + 5, x1:x2].astype(np.float32)
                if float(np.mean(np.linalg.norm(strip - bg_arr, axis=2) < 30.0)) > 0.94:
                    exp_b = step_i
                else:
                    break

            if align == "left":
                bx1 = x1
                bx2 = x2 + exp_r
            elif align == "right":
                bx1 = x1 - exp_l
                bx2 = x2
            else:
                sym_x = min(exp_l, exp_r)
                bx1 = x1 - sym_x
                bx2 = x2 + sym_x

            sym_y = min(exp_t, exp_b)
            by1 = y1 - sym_y
            by2 = y2 + sym_y
        else:
            # On artwork / titles: lock exact position (zero drift!) with tiny symmetric breathing room
            pad_x = min(6, max(2, int((x2 - x1) * 0.02)))
            pad_y = min(4, max(2, int((y2 - y1) * 0.02)))
            if align == "left":
                bx1, bx2 = x1, min(img_w, x2 + pad_x)
            elif align == "right":
                bx1, bx2 = max(0, x1 - pad_x), x2
            else:
                bx1, bx2 = max(0, x1 - pad_x), min(img_w, x2 + pad_x)
            by1, by2 = max(0, y1 - pad_y), min(img_h, y2 + pad_y)

        bx, by = bx1, by1
        bw, bh = max(1, bx2 - bx1), max(1, by2 - by1)

        font_scale = round(max(0.75, min(2.4, avg_line_h / max(18.0, img_w * 0.028))), 2)

        # Preserve original comic lettering conventions consistently across bubbles:
        alpha_chars = [c for c in text if c.isalpha()]
        is_uppercase = bool(
            alpha_chars and (sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars)) >= 0.65
        )
        # Only bright vivid colors (like red/orange/blue shouts, c_max > 145) trigger shout styling —
        # calm dark brown dialogue (e.g. #5c3518 in Murim manhwas) stays clean regular dialogue!
        is_vivid_shout_color = _is_vivid_color_hex(text_color, min_max_channel=145)
        is_shouting = (
            (is_vivid_shout_color and (font_scale >= 1.25 or "!" in text))
            or (bubble_kind == "free_text" and font_scale >= 1.55)
            or (font_scale >= 1.85 and "!" in text)
        )
        is_italic = bool(is_shouting and is_vivid_shout_color)

        # Attach BEST matching parent RT-DETR bubble & text_bubble boxes (by overlap ratio, tie-broken by tightest area)
        parent_bubble_box = None
        parent_text_box = None
        if comic_regions:
            grp_area = max(1.0, float((x2 - x1) * (y2 - y1)))
            best_b_score = (-1.0, 0.0)
            best_t_score = (-1.0, 0.0)
            for reg in comic_regions:
                ix1 = max(x1, reg.x1)
                iy1 = max(y1, reg.y1)
                ix2 = min(x2, reg.x2)
                iy2 = min(y2, reg.y2)
                if ix2 <= ix1 or iy2 <= iy1:
                    continue
                inter = float((ix2 - ix1) * (iy2 - iy1))
                cov = inter / grp_area
                if cov < 0.35:
                    continue
                reg_area = max(1.0, float(reg.w * reg.h))
                # Prefer high coverage of the text group, and among full-coverage parents prefer the tightest enclosing box
                score = (round(cov, 2), -reg_area)
                if reg.kind == "bubble" and score > best_b_score:
                    best_b_score = score
                    parent_bubble_box = (reg.x1, reg.y1, reg.x2, reg.y2)
                elif reg.kind == "text_bubble" and score > best_t_score:
                    best_t_score = score
                    parent_text_box = (reg.x1, reg.y1, reg.x2, reg.y2)

        angle_deg = _compute_bubble_angle_deg(grp)
        shadow_color, grad_bottom = _detect_shadow_and_text_gradient(
            img_rgb, x1, y1, max(1, x2 - x1), max(1, y2 - y1), text_color, bg_color, avg_line_h
        )
        # Fast initial bubble_shape (refined accurately using real contour during clean_bubbles_inpaint
        # so we only compute the CIELAB interior mask ONCE per bubble instead of 3 times!)
        bubble_shape = "free" if bubble_kind != "bubble" else "round"

        tone = _infer_default_tone(
            bubble_shape=bubble_shape,
            bubble_kind=bubble_kind,
            is_shouting=is_shouting,
            is_bold=is_bold,
            font_scale=font_scale,
            bg_color=bg_color,
            text_color=text_color,
            text=text,
        )
        if tone == "shout":
            is_shouting = True
        elif tone == "thought":
            is_italic = True

        bubbles.append(
            TextBubble(
                id=b_idx,
                x=bx,
                y=by,
                w=bw,
                h=bh,
                original_text=text,
                text_color=text_color,
                bg_color=bg_color,
                stroke_color=stroke_color,
                is_complex_bg=is_complex_bg,
                bubble_kind=bubble_kind,
                bubble_shape=bubble_shape,
                tone=tone,
                bg_mode="complex" if is_complex_bg else "solid",
                angle_deg=angle_deg,
                shadow_color=shadow_color,
                gradient_bottom_color=grad_bottom,
                is_bold=is_bold,
                font_weight=font_weight,
                is_uppercase=is_uppercase,
                is_italic=is_italic,
                is_shouting=is_shouting,
                is_vertical=is_vertical,
                align=align,
                avg_line_h=round(avg_line_h, 2),
                font_scale=font_scale,
                parent_bubble_box=parent_bubble_box,
                parent_text_box=parent_text_box,
                lines=grp,
            )
        )

    # Universal double-bubble / connected-lobe partitioning:
    # Handles BOTH (a) 2+ bubbles sharing the exact same RT-DETR figure-8 box AND
    # (b) 2+ bubbles with TWO separate overlapping RT-DETR boxes (e.g. doubled starburst thought bubbles!).
    # Always enforces a strict non-overlapping safety gap at the shared neck while keeping
    # `full_bubble_box` as the closed union box for spotless border-safe cleaning!
    for i in range(len(bubbles)):
        b = bubbles[i]
        if b.bubble_kind != "bubble" or b.parent_bubble_box is None:
            continue
        px1, py1, px2, py2 = b.parent_bubble_box
        lx1, ly1, lx2, ly2 = px1, py1, px2, py2
        ux1, uy1, ux2, uy2 = px1, py1, px2, py2
        bcx = b.x + b.w / 2.0
        bcy = b.y + b.h / 2.0
        has_overlapping_neighbor = False

        for j in range(len(bubbles)):
            if i == j:
                continue
            other = bubbles[j]
            if other.bubble_kind != "bubble" or other.parent_bubble_box is None:
                continue
            ox1, oy1, ox2, oy2 = other.parent_bubble_box
            # Check if the two bubble boxes overlap or touch within 12px (same figure-8 OR overlapping starbursts!)
            if ox2 < px1 - 12 or ox1 > px2 + 12 or oy2 < py1 - 12 or oy1 > py2 + 12:
                continue

            has_overlapping_neighbor = True
            ux1, uy1 = min(ux1, ox1), min(uy1, oy1)
            ux2, uy2 = max(ux2, ox2), max(uy2, oy2)

            ocx = other.x + other.w / 2.0
            ocy = other.y + other.h / 2.0
            dy = ocy - bcy
            dx = ocx - bcx

            # Partition strictly midway between the two text blocks with a 14px safety gap so
            # translated text in Lobe A can MATHEMATICALLY NEVER collide with Lobe B!
            if abs(dy) >= abs(dx) * 0.45:
                if dy > 0:
                    mid_y = (b.y + b.h + other.y) // 2
                    ly2 = min(ly2, max(b.y + b.h + 2, mid_y - 7))
                else:
                    mid_y = (other.y + other.h + b.y) // 2
                    ly1 = max(ly1, min(b.y - 2, mid_y + 7))
            if abs(dx) >= abs(dy) * 0.45:
                if dx > 0:
                    mid_x = (b.x + b.w + other.x) // 2
                    lx2 = min(lx2, max(b.x + b.w + 4, mid_x - 8))
                else:
                    mid_x = (other.x + other.w + b.x) // 2
                    lx1 = max(lx1, min(b.x - 4, mid_x + 8))

        if has_overlapping_neighbor:
            b.full_bubble_box = (ux1, uy1, ux2, uy2)
            b.is_partitioned_lobe = True
            b.parent_bubble_box = (
                min(lx1, b.x - 2),
                min(ly1, b.y - 2),
                max(lx2, b.x + b.w + 2),
                max(ly2, b.y + b.h + 2),
            )

    # Final safety guard: never allow two rendered TextBubbles to stack/overlap on top of each other,
    # AND merge overlapping candidate's OCR lines into the kept bubble so ZERO original text is left un-erased!
    if len(bubbles) > 1:
        deduped: List[TextBubble] = []
        # Keep larger / richer bubble when two overlap heavily
        for cand in sorted(bubbles, key=lambda b: (len(b.original_text), b.w * b.h), reverse=True):
            merged_into = None
            for ex in deduped:
                ix1 = max(cand.x, ex.x)
                iy1 = max(cand.y, ex.y)
                ix2 = min(cand.x + cand.w, ex.x + ex.w)
                iy2 = min(cand.y + cand.h, ex.y + ex.h)
                if ix2 > ix1 and iy2 > iy1:
                    inter = (ix2 - ix1) * (iy2 - iy1)
                    min_area = max(1, min(cand.w * cand.h, ex.w * ex.h))
                    if inter / min_area > 0.35:
                        merged_into = ex
                        break
            if merged_into is not None:
                # Absorb candidate's OCR lines so their polygons are ALWAYS erased during cleaning!
                existing_boxes = {(ln.x, ln.y, ln.w, ln.h) for ln in merged_into.lines}
                added_lines: List[OCRLine] = []
                for ln in cand.lines:
                    key = (ln.x, ln.y, ln.w, ln.h)
                    if key not in existing_boxes:
                        merged_into.lines.append(ln)
                        added_lines.append(ln)
                if added_lines:
                    nx1 = min(merged_into.x, cand.x)
                    ny1 = min(merged_into.y, cand.y)
                    nx2 = max(merged_into.x + merged_into.w, cand.x + cand.w)
                    ny2 = max(merged_into.y + merged_into.h, cand.y + cand.h)
                    merged_into.x, merged_into.y = nx1, ny1
                    merged_into.w, merged_into.h = max(1, nx2 - nx1), max(1, ny2 - ny1)
                    # Only append non-duplicate text if not already contained in kept text
                    cand_norm = cand.original_text.strip().lower()
                    if cand_norm and cand_norm not in merged_into.original_text.lower():
                        merged_into.original_text = _join_lines_naturally(merged_into.lines, merged_into.is_vertical)
            else:
                deduped.append(cand)
        deduped.sort(key=lambda b: (b.y // 80, b.x))
        for idx, b in enumerate(deduped, start=1):
            b.id = idx
        bubbles = deduped

    return bubbles


def _compute_bubble_angle_deg(grp: List[OCRLine]) -> float:
    """Estimate dominant tilt angle (degrees) of horizontal OCR line polygons; 0.0 if upright."""
    angles: List[float] = []
    for ln in grp:
        if ln.is_vertical or len(ln.polygon) < 2:
            continue
        p0, p1 = ln.polygon[0], ln.polygon[1]
        dx = float(p1[0]) - float(p0[0])
        dy = float(p1[1]) - float(p0[1])
        if abs(dx) < max(24.0, ln.h * 1.1):
            continue
        ang = math.degrees(math.atan2(dy, dx))
        if -40.0 <= ang <= 40.0:
            angles.append(ang)
    if not angles:
        return 0.0
    med = float(np.median(angles))
    if 4.0 <= abs(med) <= 35.0:
        return round(med, 1)
    return 0.0


def _detect_shadow_and_text_gradient(
    img_rgb: np.ndarray,
    x: int,
    y: int,
    w: int,
    h: int,
    text_color: str,
    bg_color: str,
    avg_line_h: float,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Lightweight pixel check (< 1 ms) for:
    1) Directional drop-shadow offset (+dx, +dy) under floating/title text.
    2) Vertical color gradient across tall/colored text glyphs (top vs bottom color).
    """
    img_h, img_w = img_rgb.shape[:2]
    x1, y1 = max(0, x), max(0, y)
    x2, y2 = min(img_w, x + w), min(img_h, y + h)
    if x2 - x1 < 20 or y2 - y1 < 20:
        return None, None

    roi = img_rgb[y1:y2, x1:x2].astype(np.float32)
    text_rgb = np.array([int(text_color[i : i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
    bg_rgb = np.array([int(bg_color[i : i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)

    fg_mask = np.linalg.norm(roi - text_rgb, axis=2) < 58.0
    fg_count = int(np.count_nonzero(fg_mask))
    if fg_count < 24:
        return None, None

    # 1) Vertical gradient check on tall vivid/bright text (titles, skill names, shouts)
    grad_bottom: Optional[str] = None
    if avg_line_h >= 34.0 and (_is_vivid_color_hex(text_color) or _luminance(text_rgb) > 190.0):
        ys_fg = np.where(fg_mask)[0]
        if ys_fg.size >= 40:
            y_lo = np.percentile(ys_fg, 25)
            y_hi = np.percentile(ys_fg, 75)
            if (y_hi - y_lo) >= 14:
                top_px = roi[fg_mask & (np.arange(y2 - y1)[:, None] <= y_lo)]
                bot_px = roi[fg_mask & (np.arange(y2 - y1)[:, None] >= y_hi)]
                if len(top_px) >= 16 and len(bot_px) >= 16:
                    top_med = np.median(top_px, axis=0)
                    bot_med = np.median(bot_px, axis=0)
                    if _color_distance(top_med, bot_med) >= 52.0 and _color_distance(bot_med, bg_rgb) >= 48.0:
                        grad_bottom = _rgb_to_hex(tuple(bot_med))

    # 2) Directional drop-shadow check (shift +3,+3 down-right from foreground glyphs)
    shadow_hex: Optional[str] = None
    if _luminance(text_rgb) > 150.0 and _luminance(bg_rgb) > 55.0:
        shift = max(2, min(5, int(avg_line_h * 0.08)))
        if (y2 - y1) > shift + 4 and (x2 - x1) > shift + 4:
            shifted = np.zeros_like(fg_mask)
            shifted[shift:, shift:] = fg_mask[:-shift, :-shift]
            shadow_ring = shifted & (~fg_mask)
            if np.count_nonzero(shadow_ring) >= 20:
                s_px = roi[shadow_ring]
                s_med = np.median(s_px, axis=0)
                if _luminance(s_med) < min(_luminance(bg_rgb) - 38.0, 75.0) and _color_distance(s_med, bg_rgb) > 45.0:
                    shadow_hex = _rgb_to_hex(tuple(s_med))

    return shadow_hex, grad_bottom


def _classify_bubble_shape(
    safe_interior: Optional[np.ndarray],
    bubble_kind: str,
    roi_orig: Optional[np.ndarray] = None,
) -> str:
    """
    Fast (< 1 ms) geometric + border-aura classification of a speech bubble's interior contour:
    - 'rect'    : square / rectangular narration box
    - 'radiant' : glowing / colored-aura / golden starburst emotional bubble
    - 'cloud'   : scalloped / bumpy thought bubble
    - 'spiky'   : sharp jagged shouting / shock bubble (achromatic black-outlined burst)
    - 'round'   : classic oval / round dialogue bubble
    - 'free'    : floating text directly on artwork
    """
    if bubble_kind != "bubble" or safe_interior is None:
        return "free"
    contours, _ = cv2.findContours(safe_interior, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return "round"
    cnt = max(contours, key=cv2.contourArea)
    area = float(cv2.contourArea(cnt))
    if area < 400.0:
        return "round"
    peri = float(cv2.arcLength(cnt, True))
    _, _, rw, rh = cv2.boundingRect(cnt)
    rectangularity = area / max(1.0, float(rw * rh))
    circularity = (4.0 * math.pi * area) / max(1.0, peri * peri)
    hull = cv2.convexHull(cnt)
    hull_area = float(cv2.contourArea(hull))
    solidity = area / max(1.0, hull_area)

    if rectangularity >= 0.87 and solidity >= 0.94:
        return "rect"

    # Inspect the immediate border halo ring around the bubble interior to detect glowing/colored
    # emotional starbursts (gold/amber/pink/blue aura like awe & emotional thoughts!)
    has_colored_aura = False
    if roi_orig is not None and roi_orig.shape[:2] == safe_interior.shape[:2]:
        k_ring = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21))
        ring = (cv2.dilate(safe_interior, k_ring, iterations=1) > 0) & (safe_interior == 0)
        if int(np.count_nonzero(ring)) >= 60:
            ring_px = roi_orig[ring].astype(np.float32)
            # Exclude near-white background pixels; inspect the actual border/ray ink pixels
            r_min = np.min(ring_px, axis=1)
            r_max = np.max(ring_px, axis=1)
            r_sat = (r_max - r_min) / (r_max + 1e-5)
            non_white = ring_px[r_min < 225.0]
            if len(non_white) >= 35:
                nw_min = np.min(non_white, axis=1)
                nw_max = np.max(non_white, axis=1)
                nw_sat = (nw_max - nw_min) / (nw_max + 1e-5)
                # Golden/blue/pink glowing rays have noticeable saturation and bright/mid luminance
                # whereas standard black ink outlines have low saturation (< 0.16) and dark value.
                if float(np.percentile(nw_sat, 75)) >= 0.28 and float(np.percentile(nw_max, 75)) >= 135.0:
                    has_colored_aura = True

    if has_colored_aura and (solidity < 0.91 or circularity < 0.62):
        return "radiant"

    if solidity < 0.74 and circularity < 0.42:
        return "spiky"

    if 0.74 <= solidity < 0.90 and 0.36 <= circularity < 0.66:
        return "cloud"

    return "round"


def _infer_default_tone(
    bubble_shape: str,
    bubble_kind: str,
    is_shouting: bool,
    is_bold: bool,
    font_scale: float,
    bg_color: str,
    text_color: str,
    text: str,
) -> str:
    """Infer default scanlation typographic tone from bubble geometry + color (refined by Groq when available)."""
    bg_rgb = np.array([int(bg_color[i : i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
    bg_lum = _luminance(bg_rgb)
    # System / RPG UI box: dark blue/cyan/black rectangular panel with bright/cyan/gold text
    if bubble_shape == "rect":
        b_ch, r_ch = float(bg_rgb[2]), float(bg_rgb[0])
        if (bg_lum < 85.0 and (b_ch - r_ch) > 15.0) or (
            re.search(r"[\[\]<>]|(?:LEVEL\s*UP|QUEST|STATUS|SKILL|SYSTEM|ALARM|NOTIFICATION|HP|MP)", text, re.IGNORECASE)
        ):
            return "system"
        return "narration"
    if bubble_shape == "radiant":
        return "emotion"
    if bubble_shape == "spiky" or is_shouting or ("!!" in text and font_scale >= 1.1):
        return "shout"
    if bubble_shape == "cloud":
        return "thought"
    if bubble_kind == "free_text" and font_scale < 0.92 and not is_bold:
        return "whisper"
    if font_scale < 0.82 and not is_bold and "!" not in text:
        return "whisper"
    return "dialogue"


def _build_safe_bubble_interior_mask(
    img_rgb: np.ndarray,
    bx1: int,
    by1: int,
    bx2: int,
    by2: int,
    bg_rgb: Tuple[int, int, int],
    lines: Optional[List[OCRLine]] = None,
) -> Optional[np.ndarray]:
    """
    Compute the exact interior mask of a speech bubble strictly INSIDE its outline using:
    1) Perceptual CIELAB floating-range flood-fill (handles solid white, parchment, solid dark/horror
       bubbles with red glow, AND smooth webtoon gradients white->blue/pink without half-erasure!)
    2) Edge-barrier protection + outer-border leak guard (never leaks onto artwork on open bubbles)
    3) Full internal hole filling (covers 100% of text letters, OCR-missed words, halos, and Japanese furigana!)
    4) Adaptive erosion (2-4 px based on bubble size) so letters close to the border are fully erased
       while the dark/colored outline remains 100% intact.
    """
    rh, rw = by2 - by1, bx2 - bx1
    if rh < 24 or rw < 24:
        return None

    roi_rgb = img_rgb[by1:by2, bx1:bx2]
    roi_lab = cv2.cvtColor(roi_rgb, cv2.COLOR_RGB2LAB)
    gray = cv2.cvtColor(roi_rgb, cv2.COLOR_RGB2GRAY)

    # Edge barrier stops floating flood-fill cleanly at crisp bubble borders
    edges = cv2.Canny(gray, 55, 145)
    edges_thick = cv2.dilate(edges, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)), iterations=1)

    # Estimate true interior background color from low-gradient non-text interior pixels
    grad_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    grad_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad_mag = cv2.magnitude(grad_x, grad_y)

    text_excl = np.zeros((rh, rw), dtype=np.uint8)
    if lines:
        for ln in lines:
            pts = np.array(ln.polygon, dtype=np.int32) - np.array([bx1, by1], dtype=np.int32)
            cv2.fillPoly(text_excl, [pts], 255)
        text_excl = cv2.dilate(text_excl, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17)), iterations=1)

    # Inner ring (avoiding outermost 10% ROI artwork & text glyphs) gives uncontaminated bubble background
    my0, my1 = max(2, int(rh * 0.12)), min(rh - 2, max(int(rh * 0.12) + 2, int(rh * 0.88)))
    mx0, mx1 = max(2, int(rw * 0.12)), min(rw - 2, max(int(rw * 0.12) + 2, int(rw * 0.88)))
    inner_zone = np.zeros((rh, rw), dtype=bool)
    inner_zone[my0:my1, mx0:mx1] = True

    calm_interior = inner_zone & (grad_mag < 18.0) & (text_excl == 0)
    if np.count_nonzero(calm_interior) < 40:
        calm_interior = inner_zone & (grad_mag < 26.0)

    if np.count_nonzero(calm_interior) >= 24:
        seed_lab_ref = np.median(roi_lab[calm_interior].astype(np.float32), axis=0)
    else:
        bg_px = np.uint8([[list(bg_rgb)]])
        seed_lab_ref = cv2.cvtColor(bg_px, cv2.COLOR_RGB2LAB)[0, 0].astype(np.float32)

    # Candidate interior seeds close to the bubble's calm background (spread across 4 quadrants + center)
    # Use squared Euclidean distance in CIELAB (avoids per-pixel float32 sqrt while 100% mathematically identical)
    lab_diff = roi_lab.astype(np.float32) - seed_lab_ref
    lab_dist_sq = np.sum(lab_diff * lab_diff, axis=2)
    valid_seed_mask = calm_interior & (lab_dist_sq < 576.0) & (edges_thick == 0)
    if np.count_nonzero(valid_seed_mask) < 12:
        valid_seed_mask = inner_zone & (lab_dist_sq < 1024.0) & (edges_thick == 0)

    flood_combined = np.zeros((rh, rw), dtype=np.uint8)
    seed_ys, seed_xs = np.where(valid_seed_mask)

    def _run_flood_with_barrier(barrier_u8: np.ndarray, tol: int = 7) -> np.ndarray:
        out_f = np.zeros((rh, rw), dtype=np.uint8)
        if seed_ys.size == 0:
            return out_f
        pick_indices = np.linspace(0, seed_ys.size - 1, min(8, seed_ys.size), dtype=int)
        ff_flags = 4 | (255 << 8) | cv2.FLOODFILL_MASK_ONLY
        for idx in pick_indices:
            sy, sx = int(seed_ys[idx]), int(seed_xs[idx])
            if out_f[sy, sx] > 0 or barrier_u8[sy, sx] > 0:
                continue
            ff_mask = np.zeros((rh + 2, rw + 2), dtype=np.uint8)
            ff_mask[1:-1, 1:-1] = (barrier_u8 > 0).astype(np.uint8)
            cv2.floodFill(roi_lab, ff_mask, (sx, sy), 0, (tol, tol, tol), (tol, tol, tol), ff_flags)
            region = (ff_mask[1:-1, 1:-1] == 255).astype(np.uint8) * 255

            corners_hit = (
                int(region[0, 0] > 0)
                + int(region[0, rw - 1] > 0)
                + int(region[rh - 1, 0] > 0)
                + int(region[rh - 1, rw - 1] > 0)
            )
            perim_px = np.concatenate([region[0, :], region[-1, :], region[:, 0], region[:, -1]])
            if corners_hit >= 3 or float(np.mean(perim_px > 0)) > 0.48:
                continue
            out_f = cv2.bitwise_or(out_f, region)
        return out_f

    # Pass 1: standard crisp outline barrier (3x3)
    used_sealed_barrier = False
    outer_edges_sealed = None
    flood_combined = _run_flood_with_barrier(edges_thick, tol=7)

    # Pass 1b: bridge tiny 2-3px anti-aliased gaps in black/dark bubble outlines cleanly
    # (prevents sharp-outlined bubbles sitting on bright white panels from leaking into the panel!)
    if cv2.countNonZero(flood_combined) < int(rh * rw * 0.08):
        edges_closed = cv2.morphologyEx(
            edges_thick, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        )
        flood_combined = _run_flood_with_barrier(edges_closed, tol=7)

    # Pass 2 (Starburst / radial-hair thought bubbles!): if flood-fill leaked through tiny 3-8px
    # gaps between radial black hairs, seal ONLY the non-text outer hair ring with a 15x15 kernel
    # so the radial hairs form a watertight oval barrier without touching interior text!
    if cv2.countNonZero(flood_combined) < int(rh * rw * 0.08):
        outer_edges_sealed = edges.copy()
        if cv2.countNonZero(text_excl) > 0:
            outer_edges_sealed[text_excl > 0] = 0
        sealed_barrier = cv2.dilate(
            outer_edges_sealed, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15)), iterations=1
        )
        flood_combined = _run_flood_with_barrier(sealed_barrier, tol=7)
        if cv2.countNonZero(flood_combined) >= int(rh * rw * 0.08):
            used_sealed_barrier = True

    # Pass 3 (Soft glowing / golden / pastel radiant starbursts without dark Canny edges!):
    # Tight fixed-range LAB similarity (dist < 15 from pure core) stops cleanly at soft colored rays
    # instead of floating-walking out into pale background corners!
    if cv2.countNonZero(flood_combined) < int(rh * rw * 0.08):
        for tight_sq in (225.0, 441.0, 676.0):
            is_bg = ((lab_dist_sq < tight_sq) & (edges_thick == 0 if tight_sq >= 676.0 else True)).astype(np.uint8) * 255
            num_labels, labels, _, _ = cv2.connectedComponentsWithStats(is_bg, connectivity=4)
            if num_labels <= 1:
                continue
            sub = labels[my0:my1, mx0:mx1]
            vals, counts = np.unique(sub[sub > 0], return_counts=True)
            if vals.size == 0:
                continue
            order = np.argsort(counts)[::-1]
            primary_lbl = int(vals[order[0]])
            primary_count = int(counts[order[0]])
            if primary_count < int(rh * rw * 0.08):
                continue
            comp = (labels == primary_lbl).astype(np.uint8) * 255
            for idx in order[1:4]:
                if int(counts[idx]) >= int(primary_count * 0.12):
                    comp[labels == int(vals[idx])] = 255
            corners_hit = (
                int(comp[0, 0] > 0)
                + int(comp[0, rw - 1] > 0)
                + int(comp[rh - 1, 0] > 0)
                + int(comp[rh - 1, rw - 1] > 0)
            )
            perim_px = np.concatenate([comp[0, :], comp[-1, :], comp[:, 0], comp[:, -1]])
            if corners_hit >= 3 or float(np.mean(perim_px > 0)) > 0.45:
                continue
            flood_combined = comp
            break
        if cv2.countNonZero(flood_combined) < int(rh * rw * 0.08):
            return None

    # Bridge tiny 1-2px edge gaps inside the filled background before hole-filling
    close_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    bridged = cv2.morphologyEx(flood_combined, cv2.MORPH_CLOSE, close_k)

    # Fill ALL internal holes (text letters, OCR-missed words, red horror glow, Japanese furigana!)
    contours, _ = cv2.findContours(bridged, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    # Keep primary contour and any large secondary interior contour >= 12% of primary area
    contours = sorted(contours, key=cv2.contourArea, reverse=True)
    max_area = float(cv2.contourArea(contours[0]))
    if max_area < rh * rw * 0.08:
        return None
    filled = np.zeros((rh, rw), dtype=np.uint8)
    for cnt in contours[:3]:
        if float(cv2.contourArea(cnt)) >= max_area * 0.12:
            cv2.drawContours(filled, [cnt], -1, 255, thickness=-1)

    # Adaptive erosion (2-4 px) keeps circular/spiky borders 100% intact while reaching near-edge letters!
    # When sealed_barrier (7px dilation) was already used on starburst radial hairs, expand back slightly
    # (3px) instead of double-eroding so text near the starburst edge is 100% erased without touching hairs!
    if used_sealed_barrier:
        # Expand back 4px toward the radial hairs, masking ONLY outer hair pixels outside `filled`
        # (NEVER punch holes along internal text letter edges!)
        safe_interior = cv2.dilate(filled, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)), iterations=1)
        if outer_edges_sealed is not None:
            safe_interior[(outer_edges_sealed > 0) & (filled == 0)] = 0
    else:
        min_dim = min(rh, rw)
        erode_r = 2 if min_dim < 130 else (3 if min_dim < 280 else 4)
        erode_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * erode_r + 1, 2 * erode_r + 1))
        safe_interior = cv2.erode(filled, erode_k, iterations=1)
    if cv2.countNonZero(safe_interior) < 100:
        return None
    return safe_interior


from .bubble_cleaner import (  # noqa: E402
    _add_line_to_complex_mask,
    _fit_smooth_bubble_surface,
    _is_line_bg_locally_uniform,
    _scrub_residual_ink_in_bubble,
    clean_bubbles_inpaint,
)

