"""
Surgical 3-tier manga/webtoon speech-bubble cleaning:
- Tier 1: Closed CIELAB flood-fill interior mask + solid uniform fill + post-scrub
- Tier 2: Self-verifying 2D quadratic RGB gradient surface fit (< 2 ms)
- Tier 3: Tight ink-aware LaMa-ONNX neural inpainting (with OpenCV Telea fallback)
"""
from __future__ import annotations

from typing import List, Optional, Tuple

import cv2
import numpy as np

from .image_models import OCRLine, TextBubble, _rgb_to_hex


def _fit_smooth_bubble_surface(
    roi_rgb: np.ndarray,
    safe_interior: np.ndarray,
    clean_bg_mask: np.ndarray,
) -> Optional[Tuple[np.ndarray, float]]:
    """
    Fit a smooth 2D quadratic RGB surface [1, x, y, x^2, y^2, x*y] to the clean (non-text) interior
    ring of a speech bubble (< 2 ms in NumPy).
    Returns (reconstructed_roi_rgb, mean_abs_error) if the bubble is provably a smooth gradient,
    or None if the background has real complex illustration/texture.
    """
    rh, rw = safe_interior.shape[:2]
    ys, xs = np.where(clean_bg_mask)
    if ys.size < 40:
        return None

    gray = cv2.cvtColor(roi_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
    if float(np.median(lap[clean_bg_mask])) > 10.0 or float(np.percentile(lap[clean_bg_mask], 85)) > 26.0:
        return None

    if ys.size > 1200:
        step = np.linspace(0, ys.size - 1, 1200, dtype=int)
        ys_s, xs_s = ys[step], xs[step]
    else:
        ys_s, xs_s = ys, xs

    xn = (xs_s.astype(np.float32) / max(1.0, float(rw - 1))) * 2.0 - 1.0
    yn = (ys_s.astype(np.float32) / max(1.0, float(rh - 1))) * 2.0 - 1.0
    A = np.column_stack([np.ones_like(xn), xn, yn, xn * xn, yn * yn, xn * yn])
    Y = roi_rgb[ys_s, xs_s].astype(np.float32)

    try:
        coeffs, _, _, _ = np.linalg.lstsq(A, Y, rcond=None)
    except np.linalg.LinAlgError:
        return None

    pred_sample = A @ coeffs
    err_vec = np.abs(pred_sample - Y)
    mae = float(np.mean(err_vec))
    p90_dist = float(np.percentile(np.linalg.norm(pred_sample - Y, axis=1), 90))
    if mae > 7.5 or p90_dist > 19.0:
        return None

    gy, gx = np.mgrid[0:rh, 0:rw]
    gxn = (gx.astype(np.float32) / max(1.0, float(rw - 1))) * 2.0 - 1.0
    gyn = (gy.astype(np.float32) / max(1.0, float(rh - 1))) * 2.0 - 1.0
    surf = (
        coeffs[0]
        + coeffs[1] * gxn[..., None]
        + coeffs[2] * gyn[..., None]
        + coeffs[3] * (gxn * gxn)[..., None]
        + coeffs[4] * (gyn * gyn)[..., None]
        + coeffs[5] * (gxn * gyn)[..., None]
    )
    return np.clip(surf, 0, 255).astype(np.uint8), mae


def _scrub_residual_ink_in_bubble(
    result: np.ndarray,
    bx1: int,
    by1: int,
    bx2: int,
    by2: int,
    bg_rgb: Tuple[int, int, int],
    safe_interior: Optional[np.ndarray] = None,
) -> None:
    """
    Post-cleaning safety scrub (~3 ms):
    Runs STRICTLY inside a verified `safe_interior` mask (NEVER on raw rectangles!) and erases
    only small isolated high-contrast letter/punctuation fragments (<= 1800 px).
    """
    if safe_interior is None:
        return
    rh, rw = by2 - by1, bx2 - bx1
    if rh < 20 or rw < 20:
        return
    roi = result[by1:by2, bx1:bx2]
    bg_i32 = np.array(bg_rgb, dtype=np.int32)

    check_zone = cv2.erode(safe_interior, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
    if cv2.countNonZero(check_zone) < 60:
        return

    diff_i32 = roi.astype(np.int32) - bg_i32
    dist_sq = np.sum(diff_i32 * diff_i32, axis=2)
    anomalies = ((dist_sq > 2704) & (check_zone > 0)).astype(np.uint8) * 255
    if cv2.countNonZero(anomalies) == 0:
        return

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(anomalies, connectivity=8)
    max_blob_area = min(1800, int(cv2.countNonZero(check_zone) * 0.12))
    scrub_mask = np.zeros((rh, rw), dtype=np.uint8)
    for lbl in range(1, num_labels):
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if area < 6 or area > max_blob_area:
            continue
        x = int(stats[lbl, cv2.CC_STAT_LEFT])
        y = int(stats[lbl, cv2.CC_STAT_TOP])
        w = int(stats[lbl, cv2.CC_STAT_WIDTH])
        h = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        if w > 160 or h > 60:
            continue
        if x <= 1 or y <= 1 or (x + w) >= rw - 1 or (y + h) >= rh - 1:
            continue
        scrub_mask[labels == lbl] = 255

    if cv2.countNonZero(scrub_mask) > 0:
        scrub_mask = cv2.dilate(scrub_mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
        scrub_mask = cv2.bitwise_and(scrub_mask, safe_interior)
        roi[scrub_mask > 0] = bg_rgb


def _is_line_bg_locally_uniform(img_rgb: np.ndarray, line: OCRLine, bg_rgb: Tuple[int, int, int]) -> bool:
    """
    Check if a thin ring right around ONE OCR line sits on a clean uniform background.
    """
    img_h, img_w = img_rgb.shape[:2]
    pad = 7
    ox1 = max(0, line.x - pad)
    oy1 = max(0, line.y - pad)
    ox2 = min(img_w, line.x + line.w + pad)
    oy2 = min(img_h, line.y + line.h + pad)
    ix1 = max(0, line.x)
    iy1 = max(0, line.y)
    ix2 = min(img_w, line.x + line.w)
    iy2 = min(img_h, line.y + line.h)
    if ox2 <= ox1 + 4 or oy2 <= oy1 + 4:
        return True
    outer = img_rgb[oy1:oy2, ox1:ox2]
    ring = np.ones((oy2 - oy1, ox2 - ox1), dtype=bool)
    ring[(iy1 - oy1):(iy2 - oy1), (ix1 - ox1):(ix2 - ox1)] = False
    ring_px = outer[ring].astype(np.float32)
    if ring_px.shape[0] < 12:
        return True
    bg_arr = np.array(bg_rgb, dtype=np.float32)
    dists = np.linalg.norm(ring_px - bg_arr, axis=1)
    return bool(float(np.mean(dists < 20.0)) >= 0.82)


def _add_line_to_complex_mask(complex_mask: np.ndarray, line: OCRLine, img_w: int, img_h: int) -> None:
    pts = np.array(line.polygon, dtype=np.int32)
    pad_px = max(11, min(19, int(line.h * 0.24)))
    if pad_px % 2 == 0:
        pad_px += 1
    margin = pad_px + 4
    lx1 = max(0, int(np.min(pts[:, 0])) - margin)
    ly1 = max(0, int(np.min(pts[:, 1])) - margin)
    lx2 = min(img_w, int(np.max(pts[:, 0])) + margin + 1)
    ly2 = min(img_h, int(np.max(pts[:, 1])) + margin + 1)
    if lx2 <= lx1 or ly2 <= ly1:
        return
    local_pts = pts - np.array([lx1, ly1], dtype=np.int32)
    poly_mask = np.zeros((ly2 - ly1, lx2 - lx1), dtype=np.uint8)
    cv2.fillPoly(poly_mask, [local_pts], 255)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (pad_px, pad_px))
    local_mask = cv2.dilate(poly_mask, kernel, iterations=1)
    complex_mask[ly1:ly2, lx1:lx2] = cv2.bitwise_or(complex_mask[ly1:ly2, lx1:lx2], local_mask)


def clean_bubbles_inpaint(img_rgb: np.ndarray, bubbles: List[TextBubble]) -> np.ndarray:
    """
    Surgical 3-tier bubble cleaning (zero extra RAM, VPS 2-core friendly).
    """
    if not bubbles:
        return img_rgb.copy()

    from .style_and_inpaint import _build_safe_bubble_interior_mask, _classify_bubble_shape

    img_h, img_w = img_rgb.shape[:2]
    complex_mask = np.zeros((img_h, img_w), dtype=np.uint8)
    result = img_rgb.copy()
    cleaned_full_boxes: set = set()

    for bubble in bubbles:
        bg_rgb = tuple(int(bubble.bg_color[i : i + 2], 16) for i in (1, 3, 5))
        clean_box = bubble.full_bubble_box or bubble.parent_bubble_box

        if bubble.bubble_kind == "bubble" and clean_box is not None:
            bx1, by1, bx2, by2 = clean_box
            bx1 = min(bx1 - 10, bubble.x - 16)
            by1 = min(by1 - 10, bubble.y - 16)
            bx2 = max(bx2 + 10, bubble.x + bubble.w + 16)
            by2 = max(by2 + 10, bubble.y + bubble.h + 16)
            if bubble.parent_text_box is not None:
                tx1, ty1, tx2, ty2 = bubble.parent_text_box
                bx1 = min(bx1, tx1 - 16)
                by1 = min(by1, ty1 - 16)
                bx2 = max(bx2, tx2 + 16)
                by2 = max(by2, ty2 + 16)
            bx1, by1 = max(0, bx1), max(0, by1)
            bx2, by2 = min(img_w, bx2), min(img_h, by2)

            box_lines = list(bubble.lines)
            if bubble.full_bubble_box is not None:
                for sib in bubbles:
                    if sib is not bubble and sib.full_bubble_box == bubble.full_bubble_box:
                        box_lines.extend(sib.lines)

            safe_interior = _build_safe_bubble_interior_mask(
                img_rgb, bx1, by1, bx2, by2, bg_rgb, lines=box_lines
            )
            if safe_interior is not None:
                rh, rw = by2 - by1, bx2 - bx1
                roi_orig = img_rgb[by1:by2, bx1:bx2]

                text_excl = np.zeros((rh, rw), dtype=np.uint8)
                if bubble.parent_text_box is not None:
                    tx1, ty1, tx2, ty2 = bubble.parent_text_box
                    pad_t = 16
                    rx1 = max(0, tx1 - pad_t - bx1)
                    ry1 = max(0, ty1 - pad_t - by1)
                    rx2 = min(rw, tx2 + pad_t - bx1)
                    ry2 = min(rh, ty2 + pad_t - by1)
                    if rx2 > rx1 and ry2 > ry1:
                        text_excl[ry1:ry2, rx1:rx2] = 255
                for line in box_lines:
                    pts = np.array(line.polygon, dtype=np.int32) - np.array([bx1, by1], dtype=np.int32)
                    cv2.fillPoly(text_excl, [pts], 255)
                text_excl = cv2.dilate(
                    text_excl, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21)), iterations=1
                )

                clean_bg_mask = (safe_interior > 0) & (text_excl == 0)
                if int(np.count_nonzero(clean_bg_mask)) < 40:
                    inner_eroded = cv2.erode(
                        safe_interior,
                        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15)),
                        iterations=1,
                    )
                    ring_mask = (safe_interior > 0) & (inner_eroded == 0)
                    if int(np.count_nonzero(ring_mask)) >= 30:
                        clean_bg_mask = ring_mask

                covered_lines: List[OCRLine] = []
                uncovered_lines: List[OCRLine] = []
                l_mask = np.zeros((rh, rw), dtype=np.uint8)
                for line in bubble.lines:
                    l_mask.fill(0)
                    pts = np.array(line.polygon, dtype=np.int32) - np.array([bx1, by1], dtype=np.int32)
                    cv2.fillPoly(l_mask, [pts], 255)
                    l_nz = max(1, int(cv2.countNonZero(l_mask)))
                    l_cov = float(cv2.countNonZero(cv2.bitwise_and(l_mask, safe_interior))) / l_nz
                    if l_cov >= 0.62:
                        covered_lines.append(line)
                    else:
                        uncovered_lines.append(line)

                if covered_lines and int(np.count_nonzero(clean_bg_mask)) >= 30:
                    bg_samples = roi_orig[clean_bg_mask].astype(np.float32)
                    true_bg_med = np.median(bg_samples, axis=0)
                    s_diff = bg_samples - true_bg_med
                    sample_dists = np.sqrt(np.sum(s_diff * s_diff, axis=1))
                    p85_dist = float(np.percentile(sample_dists, 85))
                    inlier_thresh = max(28.0, p85_dist * 1.8)
                    roi_diff = roi_orig.astype(np.float32) - true_bg_med
                    clean_inliers = clean_bg_mask & (
                        np.sum(roi_diff * roi_diff, axis=2) <= (inlier_thresh * inlier_thresh)
                    )

                    alpha = cv2.GaussianBlur((safe_interior > 0).astype(np.float32), (3, 3), 0)
                    alpha = np.clip(alpha * 1.35, 0.0, 1.0)[..., None]

                    cleaned_tier12 = False
                    if p85_dist < 13.0:
                        true_bg_rgb = tuple(int(round(v)) for v in true_bg_med)
                        if clean_box not in cleaned_full_boxes:
                            bg_f = np.array(true_bg_rgb, dtype=np.float32)[None, None, :]
                            roi_cur = result[by1:by2, bx1:bx2]
                            blended = bg_f * alpha + roi_cur.astype(np.float32) * (1.0 - alpha)
                            result[by1:by2, bx1:bx2] = np.clip(blended, 0, 255).astype(np.uint8)
                            _scrub_residual_ink_in_bubble(result, bx1, by1, bx2, by2, true_bg_rgb, safe_interior)
                            cleaned_full_boxes.add(clean_box)
                        bubble.bg_color = _rgb_to_hex(true_bg_rgb)
                        bubble.is_complex_bg = False
                        bubble.bg_mode = "solid"
                        cleaned_tier12 = True
                    else:
                        grad_fit = _fit_smooth_bubble_surface(roi_orig, safe_interior, clean_inliers)
                        if grad_fit is not None:
                            if clean_box not in cleaned_full_boxes:
                                surf_rgb, _ = grad_fit
                                roi_cur = result[by1:by2, bx1:bx2]
                                blended = surf_rgb.astype(np.float32) * alpha + roi_cur.astype(np.float32) * (1.0 - alpha)
                                result[by1:by2, bx1:bx2] = np.clip(blended, 0, 255).astype(np.uint8)
                                cleaned_full_boxes.add(clean_box)
                            bubble.bg_color = _rgb_to_hex(tuple(int(round(v)) for v in true_bg_med))
                            bubble.is_complex_bg = False
                            bubble.bg_mode = "gradient"
                            cleaned_tier12 = True

                    if cleaned_tier12:
                        bubble._cached_interior = (bx1, by1, safe_interior)
                        if not bubble.is_partitioned_lobe:
                            bubble.bubble_shape = _classify_bubble_shape(safe_interior, bubble.bubble_kind)
                            if bubble.bubble_shape == "rect" and bubble.tone == "dialogue":
                                bubble.tone = "narration"
                            elif bubble.bubble_shape == "spiky" and bubble.tone == "dialogue":
                                bubble.tone = "shout"
                                bubble.is_shouting = True
                        for uline in uncovered_lines:
                            _add_line_to_complex_mask(complex_mask, uline, img_w, img_h)
                        continue

        if not bubble.is_complex_bg:
            for line in bubble.lines:
                if _is_line_bg_locally_uniform(img_rgb, line, bg_rgb):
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
                    _add_line_to_complex_mask(complex_mask, line, img_w, img_h)
        else:
            bubble.bg_mode = "complex"
            for line in bubble.lines:
                _add_line_to_complex_mask(complex_mask, line, img_w, img_h)

            if bubble.bubble_kind == "bubble" and bubble.parent_text_box is not None:
                tx1, ty1, tx2, ty2 = bubble.parent_text_box
                tx1, ty1 = max(0, tx1 - 6), max(0, ty1 - 6)
                tx2, ty2 = min(img_w, tx2 + 6), min(img_h, ty2 + 6)
                if tx2 > tx1 + 10 and ty2 > ty1 + 10:
                    roi = img_rgb[ty1:ty2, tx1:tx2].astype(np.float32)
                    bg_arr = np.array(bg_rgb, dtype=np.float32)
                    stroke_hits = (np.linalg.norm(roi - bg_arr, axis=2) > 58.0).astype(np.uint8) * 255
                    k_glow = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
                    stroke_hits = cv2.dilate(stroke_hits, k_glow, iterations=1)
                    complex_mask[ty1:ty2, tx1:tx2] = cv2.bitwise_or(complex_mask[ty1:ty2, tx1:tx2], stroke_hits)

    if np.count_nonzero(complex_mask) > 0:
        from .lama_inpainter import inpaint_with_lama

        lama_out = inpaint_with_lama(result, complex_mask)
        if lama_out is not None:
            result = lama_out
        else:
            bgr = cv2.cvtColor(result, cv2.COLOR_RGB2BGR)
            cleaned_bgr = cv2.inpaint(bgr, complex_mask, inpaintRadius=3, flags=cv2.INPAINT_TELEA)
            result = cv2.cvtColor(cleaned_bgr, cv2.COLOR_BGR2RGB)

    return result
