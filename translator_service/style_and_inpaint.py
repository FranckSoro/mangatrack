"""
Zero-AI pixel-level style extraction (text color, background color, stroke),
speech-bubble spatial grouping, and OpenCV bubble cleaning (inpainting).
"""
from __future__ import annotations

import base64
import io
import math
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image


@dataclass
class OCRLine:
    """Raw OCR detection for a single line of text."""
    text: str
    confidence: float
    # Polygon [[x1,y1], [x2,y2], [x3,y3], [x4,y4]]
    polygon: List[List[float]]
    x: int
    y: int
    w: int
    h: int
    is_vertical: bool = False


@dataclass
class TextBubble:
    """Grouped speech bubble or text region with extracted visual style."""
    id: int
    x: int
    y: int
    w: int
    h: int
    original_text: str
    translated_text: str = ""
    text_color: str = "#111111"
    bg_color: str = "#FFFFFF"
    stroke_color: Optional[str] = None
    is_complex_bg: bool = False
    bubble_kind: str = "bubble"  # "bubble" | "free_text"
    is_bold: bool = False
    font_weight: int = 700       # 400 (regular) | 700 (comic bold) | 800 (heavy/title)
    is_uppercase: bool = False
    is_italic: bool = False
    is_shouting: bool = False
    is_vertical: bool = False
    align: str = "center"        # "left" | "center" | "right"
    avg_line_h: float = 24.0     # Original OCR average line height in px (anchors font size!)
    font_scale: float = 1.0
    parent_bubble_box: Optional[Tuple[int, int, int, int]] = None
    parent_text_box: Optional[Tuple[int, int, int, int]] = None
    lines: List[OCRLine] = field(default_factory=list)


def _rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _luminance(rgb: np.ndarray) -> float:
    return float(0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2])


def _color_distance(c1: np.ndarray, c2: np.ndarray) -> float:
    diff = c1.astype(np.float32) - c2.astype(np.float32)
    return float(np.sqrt(np.sum(diff * diff)))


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

    # Snap near-black and near-white to crisp readable values, while keeping vivid colors intact!
    c_min, c_max = float(np.min(text_center)), float(np.max(text_center))
    sat = (c_max - c_min) / (c_max + 1e-5)
    lum = _luminance(text_center)
    if sat < 0.18:
        if lum < 65:
            text_center = np.array([17, 17, 17], dtype=np.float32)
        elif lum > 215:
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

    # Guarantee readable stroke on complex/textured backgrounds
    if is_complex_bg and not stroke_hex:
        stroke_hex = "#111111" if _luminance(text_center) > 135 else "#FFFFFF"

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
        align = _detect_block_alignment(grp)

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
        is_colored_ink = text_color not in ("#111111", "#ffffff")
        # Use heavy display font ONLY for genuinely big titles/colored shouts (not normal speech bubbles!)
        is_shouting = (
            (is_colored_ink and (font_scale >= 1.25 or "!" in text))
            or (bubble_kind == "free_text" and font_scale >= 1.55)
            or (font_scale >= 1.85 and "!" in text)
        )
        is_italic = is_shouting or (is_colored_ink and is_uppercase)

        # Attach parent RT-DETR bubble & text_bubble boxes for oval typesetting + complete dark-bubble cleanup
        parent_bubble_box = None
        parent_text_box = None
        if comic_regions:
            cx_g = (x1 + x2) // 2
            cy_g = (y1 + y2) // 2
            for reg in comic_regions:
                if reg.x1 <= cx_g <= reg.x2 and reg.y1 <= cy_g <= reg.y2:
                    if reg.kind == "bubble" and parent_bubble_box is None:
                        parent_bubble_box = (reg.x1, reg.y1, reg.x2, reg.y2)
                    elif reg.kind == "text_bubble" and parent_text_box is None:
                        parent_text_box = (reg.x1, reg.y1, reg.x2, reg.y2)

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

    # Partition shared figure-8 `parent_bubble_box` so each lobe of a connected double-bubble
    # centers and wraps cleanly inside ITS OWN circle instead of colliding at the shared neck!
    by_parent: dict[Tuple[int, int, int, int], List[TextBubble]] = {}
    for b in bubbles:
        if b.parent_bubble_box is not None:
            by_parent.setdefault(b.parent_bubble_box, []).append(b)
    for shared_box, sibs in by_parent.items():
        if len(sibs) < 2:
            continue
        px1, py1, px2, py2 = shared_box
        for b in sibs:
            lx1, ly1, lx2, ly2 = px1, py1, px2, py2
            bcx = b.x + b.w / 2.0
            bcy = b.y + b.h / 2.0
            for other in sibs:
                if other is b:
                    continue
                ocx = other.x + other.w / 2.0
                ocy = other.y + other.h / 2.0
                dy = ocy - bcy
                dx = ocx - bcx
                if abs(dy) >= abs(dx) * 0.6:
                    # Vertically separated lobes (classic snowman / diagonal figure-8 double bubble)
                    if dy > 0:
                        mid_y = (b.y + b.h + other.y) // 2
                        ly2 = min(ly2, max(b.y + b.h + 18, mid_y + 10))
                    else:
                        mid_y = (other.y + other.h + b.y) // 2
                        ly1 = max(ly1, min(b.y - 18, mid_y - 10))
                if abs(dx) >= abs(dy) * 0.6:
                    # Horizontally offset lobes (also trims diagonal snowman width so text stays in its own circle!)
                    if dx > 0:
                        mid_x = (b.x + b.w + other.x) // 2
                        lx2 = min(lx2, max(b.x + b.w + 36, mid_x + 24))
                    else:
                        mid_x = (other.x + other.w + b.x) // 2
                        lx1 = max(lx1, min(b.x - 36, mid_x - 24))
            b.parent_bubble_box = (
                min(lx1, b.x - 8),
                min(ly1, b.y - 8),
                max(lx2, b.x + b.w + 8),
                max(ly2, b.y + b.h + 8),
            )

    # Final safety guard: never allow two rendered TextBubbles to stack/overlap on top of each other!
    if len(bubbles) > 1:
        deduped: List[TextBubble] = []
        # Keep larger / richer bubble when two overlap heavily
        for cand in sorted(bubbles, key=lambda b: (len(b.original_text), b.w * b.h), reverse=True):
            overlaps_existing = False
            for ex in deduped:
                ix1 = max(cand.x, ex.x)
                iy1 = max(cand.y, ex.y)
                ix2 = min(cand.x + cand.w, ex.x + ex.w)
                iy2 = min(cand.y + cand.h, ex.y + ex.h)
                if ix2 > ix1 and iy2 > iy1:
                    inter = (ix2 - ix1) * (iy2 - iy1)
                    min_area = max(1, min(cand.w * cand.h, ex.w * ex.h))
                    if inter / min_area > 0.35:
                        overlaps_existing = True
                        break
            if not overlaps_existing:
                deduped.append(cand)
        deduped.sort(key=lambda b: (b.y // 80, b.x))
        for idx, b in enumerate(deduped, start=1):
            b.id = idx
        bubbles = deduped

    return bubbles


def _build_safe_bubble_interior_mask(
    img_rgb: np.ndarray,
    bx1: int,
    by1: int,
    bx2: int,
    by2: int,
    bg_rgb: Tuple[int, int, int],
) -> Optional[np.ndarray]:
    """
    Compute the exact interior mask of a uniform speech bubble strictly INSIDE its outline
    (eroded by 4px so we NEVER chop the circular/oval border of the bubble, while erasing 100%
    of all ink inside the bubble including stylized letters partially missed by OCR).
    Returns a uint8 mask of shape (by2 - by1, bx2 - bx1) with 255 inside safe interior, or None.
    """
    rh, rw = by2 - by1, bx2 - bx1
    if rh < 24 or rw < 24:
        return None
    roi = img_rgb[by1:by2, bx1:bx2].astype(np.float32)
    bg_arr = np.array(bg_rgb, dtype=np.float32)
    is_bg = (np.linalg.norm(roi - bg_arr, axis=2) < 42.0).astype(np.uint8) * 255

    # Find the LARGEST connected background component overlapping the central 60% of the bubble
    # (Never pick labels[cy, cx] blindly — center can land inside the tiny white hole of a letter like 'O' or 'R'!)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(is_bg, connectivity=4)
    if num_labels <= 1:
        return None

    y0, y1 = int(rh * 0.2), max(int(rh * 0.2) + 1, int(rh * 0.8))
    x0, x1 = int(rw * 0.2), max(int(rw * 0.2) + 1, int(rw * 0.8))
    sub = labels[y0:y1, x0:x1]
    vals, counts = np.unique(sub[sub > 0], return_counts=True)
    if vals.size == 0:
        return None

    # Keep the largest central background component (and any secondary large interior pocket >= 15% of its area)
    order = np.argsort(counts)[::-1]
    primary_lbl = int(vals[order[0]])
    primary_count = int(counts[order[0]])
    if primary_count < int(rh * rw * 0.08):
        return None

    comp = (labels == primary_lbl).astype(np.uint8) * 255
    for idx in order[1:3]:
        if int(counts[idx]) >= int(primary_count * 0.15):
            comp[labels == int(vals[idx])] = 255

    # Fill all internal holes (the text letters!) inside the bubble's background component
    contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    filled = np.zeros((rh, rw), dtype=np.uint8)
    cv2.drawContours(filled, contours, -1, 255, thickness=-1)

    # Erode by 5px so we stay strictly inside the bubble border (never erase the dark/colored outline!)
    erode_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    safe_interior = cv2.erode(filled, erode_k, iterations=1)
    if cv2.countNonZero(safe_interior) < 100:
        return None
    return safe_interior


def clean_bubbles_inpaint(img_rgb: np.ndarray, bubbles: List[TextBubble]) -> np.ndarray:
    """
    Cleanly erase original text inside detected bubbles WITHOUT blurry OpenCV blobs
    and WITHOUT ever chopping the speech-bubble outline:
    - On uniform speech bubbles (white, cream, black, tinted): crisp solid fill clamped strictly
      inside the bubble's eroded interior mask (erases 100% of original ink, even partially OCR'd
      brush words, while keeping the circular bubble border 100% intact!).
    - On complex/textured artwork (floating titles, SFX, text over drawings):
      uses LaMa-ONNX neural inpainting on tight text-line masks.
    """
    if not bubbles:
        return img_rgb.copy()

    img_h, img_w = img_rgb.shape[:2]
    complex_mask = np.zeros((img_h, img_w), dtype=np.uint8)
    result = img_rgb.copy()

    for bubble in bubbles:
        bg_rgb = tuple(int(bubble.bg_color[i : i + 2], 16) for i in (1, 3, 5))
        if not bubble.is_complex_bg:
            if bubble.bubble_kind == "bubble" and bubble.parent_bubble_box is not None:
                bx1, by1, bx2, by2 = bubble.parent_bubble_box
                # Always expand ROI to cover the full union of parent_bubble, parent_text, and all OCR lines!
                # (RT-DETR occasionally clips a spiky bubble's top/bottom border below/above the top text line.)
                bx1 = min(bx1, bubble.x - 16)
                by1 = min(by1, bubble.y - 16)
                bx2 = max(bx2, bubble.x + bubble.w + 16)
                by2 = max(by2, bubble.y + bubble.h + 16)
                if bubble.parent_text_box is not None:
                    tx1, ty1, tx2, ty2 = bubble.parent_text_box
                    bx1 = min(bx1, tx1 - 16)
                    by1 = min(by1, ty1 - 16)
                    bx2 = max(bx2, tx2 + 16)
                    by2 = max(by2, ty2 + 16)
                bx1, by1 = max(0, bx1), max(0, by1)
                bx2, by2 = min(img_w, bx2), min(img_h, by2)
                safe_interior = _build_safe_bubble_interior_mask(img_rgb, bx1, by1, bx2, by2, bg_rgb)
                if safe_interior is not None:
                    rh, rw = by2 - by1, bx2 - bx1
                    erase_mask = np.zeros((rh, rw), dtype=np.uint8)

                    # Cover full RT-DETR text_bubble box (catches stylized brush words OCR missed!)
                    if bubble.parent_text_box is not None:
                        tx1, ty1, tx2, ty2 = bubble.parent_text_box
                        pad_t = 14
                        rx1 = max(0, tx1 - pad_t - bx1)
                        ry1 = max(0, ty1 - pad_t - by1)
                        rx2 = min(rw, tx2 + pad_t - bx1)
                        ry2 = min(rh, ty2 + pad_t - by1)
                        if rx2 > rx1 and ry2 > ry1:
                            erase_mask[ry1:ry2, rx1:rx2] = 255

                    # Also cover every detected OCR line polygon
                    for line in bubble.lines:
                        pts = np.array(line.polygon, dtype=np.int32) - np.array([bx1, by1], dtype=np.int32)
                        cv2.fillPoly(erase_mask, [pts], 255)

                    k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
                    erase_mask = cv2.dilate(erase_mask, k_dil, iterations=1)
                    # Strictly clamp to the eroded bubble interior so the outline is NEVER touched!
                    clamped = cv2.bitwise_and(erase_mask, safe_interior)
                    # Safety guard: if safe_interior missed >45% of detected OCR lines (e.g. open/split bubble),
                    # also erase the tight OCR line polygons directly so original text NEVER leaks behind!
                    if cv2.countNonZero(clamped) >= int(cv2.countNonZero(erase_mask) * 0.55):
                        roi = result[by1:by2, bx1:bx2]
                        roi[clamped > 0] = bg_rgb
                        continue

            # Fallback when no parent_bubble_box exists: tight local polygon fill
            for line in bubble.lines:
                pts = np.array(line.polygon, dtype=np.int32)
                pad = 6
                lx1 = max(0, int(np.min(pts[:, 0])) - pad)
                ly1 = max(0, int(np.min(pts[:, 1])) - pad)
                lx2 = min(img_w, int(np.max(pts[:, 0])) + pad + 1)
                ly2 = min(img_h, int(np.max(pts[:, 1])) + pad + 1)
                if lx2 <= lx1 or ly2 <= ly1:
                    continue
                local_pts = pts - np.array([lx1, ly1], dtype=np.int32)
                poly_mask = np.zeros((ly2 - ly1, lx2 - lx1), dtype=np.uint8)
                cv2.fillPoly(poly_mask, [local_pts], 255)
                kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
                local_mask = cv2.dilate(poly_mask, kernel, iterations=1)
                roi = result[ly1:ly2, lx1:lx2]
                roi[local_mask > 0] = bg_rgb
        else:
            # Tight mask on local bbox so LaMa cleanly erases all original letters with minimal RAM.
            for line in bubble.lines:
                pts = np.array(line.polygon, dtype=np.int32)
                pad_px = max(9, min(17, int(line.h * 0.20)))
                if pad_px % 2 == 0:
                    pad_px += 1
                margin = pad_px + 2
                lx1 = max(0, int(np.min(pts[:, 0])) - margin)
                ly1 = max(0, int(np.min(pts[:, 1])) - margin)
                lx2 = min(img_w, int(np.max(pts[:, 0])) + margin + 1)
                ly2 = min(img_h, int(np.max(pts[:, 1])) + margin + 1)
                if lx2 <= lx1 or ly2 <= ly1:
                    continue
                local_pts = pts - np.array([lx1, ly1], dtype=np.int32)
                poly_mask = np.zeros((ly2 - ly1, lx2 - lx1), dtype=np.uint8)
                cv2.fillPoly(poly_mask, [local_pts], 255)
                kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (pad_px, pad_px))
                local_mask = cv2.dilate(poly_mask, kernel, iterations=1)
                complex_mask[ly1:ly2, lx1:lx2] = cv2.bitwise_or(complex_mask[ly1:ly2, lx1:lx2], local_mask)

            # For textured/dark speech bubbles (e.g. horror bubbles with glowing red/white font),
            # if OCR missed a stylized line inside the confirmed RT-DETR text_bubble box (like "YET???"),
            # also mask remaining high-contrast glowing strokes inside parent_text_box so ZERO English leaks behind!
            if bubble.bubble_kind == "bubble" and bubble.parent_text_box is not None:
                tx1, ty1, tx2, ty2 = bubble.parent_text_box
                tx1, ty1 = max(0, tx1), max(0, ty1)
                tx2, ty2 = min(img_w, tx2), min(img_h, ty2)
                if tx2 > tx1 + 10 and ty2 > ty1 + 10:
                    roi = img_rgb[ty1:ty2, tx1:tx2].astype(np.float32)
                    bg_arr = np.array(bg_rgb, dtype=np.float32)
                    # High-contrast ink/glow strokes far from the dark bubble background
                    stroke_hits = (np.linalg.norm(roi - bg_arr, axis=2) > 70.0).astype(np.uint8) * 255
                    # Dilate slightly to cover glow halo around missed horror letters
                    k_glow = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
                    stroke_hits = cv2.dilate(stroke_hits, k_glow, iterations=1)
                    complex_mask[ty1:ty2, tx1:tx2] = cv2.bitwise_or(complex_mask[ty1:ty2, tx1:tx2], stroke_hits)

    if np.count_nonzero(complex_mask) > 0:
        from .lama_inpainter import inpaint_with_lama

        lama_out = inpaint_with_lama(result, complex_mask)
        if lama_out is not None:
            result = lama_out
        else:
            # Fallback if LaMa model is unavailable
            bgr = cv2.cvtColor(result, cv2.COLOR_RGB2BGR)
            cleaned_bgr = cv2.inpaint(bgr, complex_mask, inpaintRadius=3, flags=cv2.INPAINT_TELEA)
            result = cv2.cvtColor(cleaned_bgr, cv2.COLOR_BGR2RGB)

    return result


def encode_image_data_uri(img_rgb: np.ndarray, quality: int = 90) -> str:
    """Encode an RGB NumPy array as a crisp ephemeral base64 WebP data URI (fast method=1, in RAM only)."""
    pil_img = Image.fromarray(img_rgb)
    buf = io.BytesIO()
    pil_img.save(buf, format="WEBP", quality=quality, method=1)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/webp;base64,{b64}"


def raw_bytes_to_data_uri(raw_bytes: bytes) -> Optional[str]:
    """Wrap original image bytes directly into a data URI without expensive decode/re-encode."""
    if raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
        mime = "image/webp"
    elif raw_bytes.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    else:
        return None
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}"


def decode_image_bytes(raw_bytes: bytes, max_width: int = 1120) -> Tuple[np.ndarray, bool]:
    """Decode raw image bytes into RGB NumPy array. Returns (img_rgb, was_resized)."""
    pil_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    was_resized = False
    if pil_img.width > max_width:
        ratio = max_width / float(pil_img.width)
        new_h = max(1, int(pil_img.height * ratio))
        pil_img = pil_img.resize((max_width, new_h), Image.Resampling.LANCZOS)
        was_resized = True
    return np.array(pil_img), was_resized
