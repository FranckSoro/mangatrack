r"""
Local visual & performance benchmark for MangaTrack's translation pipeline.
Simulates production VPS constraints (LOW_MEM_MODE=1, 2 vCPU / 2 GB RAM) strictly locally.

Usage:
    # Run synthetic stress-test suite (white, gradient, spiky, narration, dark glow, narrow vertical, complex bg):
    .\.env\Scripts\python.exe translator_service\scripts\bench_local.py --synthetic

    # Run on your own real manga/webtoon pages (directory or single image):
    .\.env\Scripts\python.exe translator_service\scripts\bench_local.py --input path/to/pages --source en --target fr

Outputs side-by-side comparison PNGs (Original | Cleaned Only | Translated Final)
in translator_service/scripts/_bench_out/ along with per-stage latency and peak RSS RAM.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import time
from pathlib import Path
from typing import List, Tuple

# Force VPS-like LOW_MEM_MODE BEFORE importing translator_service modules
os.environ.setdefault("LOW_MEM_MODE", "1")
os.environ.setdefault("INFERENCE_CONCURRENCY", "1")
os.environ.setdefault("ONNX_INTRA_THREADS", "1")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from translator_service.bubble_detector import detect_comic_regions
from translator_service.filters import filter_bubbles_for_quality
from translator_service.ocr_engine import detect_ocr_lines, detect_ocr_lines_in_regions
from translator_service.style_and_inpaint import (
    clean_bubbles_inpaint,
    decode_image_bytes,
    group_lines_into_bubbles,
)
from translator_service.typesetter import render_translated_bubbles_onto_image

OUT_DIR = Path(__file__).resolve().parent / "_bench_out"
FONTS_DIR = ROOT / "translator_service" / "fonts"


def get_rss_mb() -> float:
    """Return current process RSS memory in MB (Windows & Linux compatible, zero extra deps)."""
    try:
        if os.name == "nt":
            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            get_mem = getattr(ctypes.windll.kernel32, "K32GetProcessMemoryInfo", None)
            if get_mem is None:
                get_mem = ctypes.windll.psapi.GetProcessMemoryInfo
            if get_mem(handle, ctypes.byref(counters), counters.cb):
                return counters.WorkingSetSize / (1024.0 * 1024.0)
        else:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


def _load_demo_font(size: int) -> ImageFont.FreeTypeFont:
    for name in ("ComicNeue-Bold.ttf", "ComicNeue-Regular.ttf"):
        p = FONTS_DIR / name
        if p.exists():
            return ImageFont.truetype(str(p), size=size)
    return ImageFont.load_default()


def build_synthetic_stress_page() -> Tuple[np.ndarray, dict]:
    """
    Create a realistic 900x2100 webtoon-style stress page containing the 6 classic failure cases:
    1. Classic white oval bubble with an extra edge punctuation/small line near the bottom border
    2. Soft vertical gradient bubble (white -> pale sky blue) that breaks fixed RGB thresholds
    3. Rectangular parchment narration box
    4. Spiky shouting bubble with vivid red text
    5. Dark textured/horror bubble with white text + red outer glow
    6. Narrow vertical Japanese-style oval bubble (tests hyphenation & condensing for long FR/DE text)
    """
    w, h = 900, 2100
    # Moody multi-tone comic panel background with diagonal speedlines
    y_grid = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    x_grid = np.linspace(0, 1, w, dtype=np.float32)[None, :]
    bg = np.zeros((h, w, 3), dtype=np.uint8)
    bg[:, :, 0] = np.clip(45 + 70 * y_grid + 30 * x_grid, 0, 255).astype(np.uint8)
    bg[:, :, 1] = np.clip(55 + 50 * (1 - y_grid) + 25 * x_grid, 0, 255).astype(np.uint8)
    bg[:, :, 2] = np.clip(80 + 60 * y_grid, 0, 255).astype(np.uint8)

    # Panel dividers & speedlines
    for i in range(0, h, 35):
        cv2.line(bg, (0, i), (w, i + 120), (35, 42, 62), 2)
    cv2.rectangle(bg, (20, 20), (w - 20, 680), (15, 15, 20), 6)
    cv2.rectangle(bg, (20, 710), (w - 20, 1380), (15, 15, 20), 6)
    cv2.rectangle(bg, (20, 1410), (w - 20, 2060), (15, 15, 20), 6)

    pil = Image.fromarray(bg)
    draw = ImageDraw.Draw(pil)
    f_reg = _load_demo_font(28)
    f_small = _load_demo_font(18)
    f_big = _load_demo_font(36)

    # 1. White oval bubble with text + small near-edge word
    draw.ellipse((60, 60, 420, 310), fill=(255, 255, 255), outline=(15, 15, 18), width=4)
    draw.multiline_text((135, 115), "DON'T MOVE\nANOTHER INCH!", fill=(18, 18, 22), font=f_reg, align="center")
    draw.text((205, 252), "GOT IT?!", fill=(25, 25, 30), font=f_small)

    # 2. Gradient bubble (white -> pale blue/pink) - classically half-erased by fixed RGB norm!
    gx1, gy1, gx2, gy2 = 470, 80, 845, 340
    grad_mask = Image.new("L", (gx2 - gx1, gy2 - gy1), 0)
    ImageDraw.Draw(grad_mask).ellipse((0, 0, gx2 - gx1 - 1, gy2 - gy1 - 1), fill=255)
    grad_arr = np.zeros((gy2 - gy1, gx2 - gx1, 3), dtype=np.uint8)
    for row_i in range(gy2 - gy1):
        t = row_i / max(1, gy2 - gy1 - 1)
        grad_arr[row_i, :, 0] = int(252 - 55 * t)
        grad_arr[row_i, :, 1] = int(250 - 30 * t)
        grad_arr[row_i, :, 2] = int(255 - 5 * t)
    pil.paste(Image.fromarray(grad_arr), (gx1, gy1), grad_mask)
    draw.ellipse((gx1, gy1, gx2, gy2), outline=(22, 24, 34), width=4)
    draw.multiline_text((535, 150), "THIS AURA...\nIT'S NOT NORMAL!", fill=(20, 22, 32), font=f_reg, align="center")

    # 3. Rectangular parchment narration box
    draw.rectangle((90, 400, 800, 610), fill=(246, 238, 218), outline=(20, 18, 16), width=4)
    draw.multiline_text(
        (145, 445),
        "THREE HUNDRED YEARS AGO, THE FIRST\nEMPEROR SEALED THE ABYSSAL GATE.",
        fill=(25, 22, 20),
        font=f_reg,
        align="center",
    )

    # 4. Spiky shout bubble with red text
    cx, cy, rx, ry = 270, 960, 210, 175
    pts = []
    for k in range(32):
        ang = (2.0 * np.pi * k) / 32.0
        scale = 1.08 if (k % 2 == 0) else 0.78
        pts.append((cx + rx * scale * np.cos(ang), cy + ry * scale * np.sin(ang)))
    draw.polygon(pts, fill=(255, 255, 255), outline=(15, 15, 18), width=4)
    draw.multiline_text((155, 910), "IMPOSSIBLE!!\nSTOP HIM NOW!", fill=(215, 24, 36), font=f_big, align="center")

    # 5. Narrow vertical Japanese-style oval bubble (will receive long French sentence!)
    draw.ellipse((595, 760, 815, 1290), fill=(255, 255, 255), outline=(15, 15, 18), width=4)
    draw.multiline_text(
        (638, 920),
        "WE MUST\nRETREAT\nBEFORE\nNIGHTFALL.",
        fill=(18, 18, 22),
        font=f_reg,
        align="center",
    )

    # 6. Dark horror bubble with white text + red glow
    draw.ellipse((110, 1490, 790, 1940), fill=(18, 16, 22), outline=(8, 8, 10), width=6)
    glow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow_layer)
    gdraw.multiline_text(
        (215, 1645),
        "YOU HAVE AWAKENED\nTHE DARKNESS.",
        fill=(235, 30, 45, 255),
        font=f_big,
        stroke_width=8,
        stroke_fill=(235, 30, 45, 255),
        align="center",
    )
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=6))
    pil = Image.alpha_composite(pil.convert("RGBA"), glow_layer).convert("RGB")
    draw = ImageDraw.Draw(pil)
    draw.multiline_text(
        (215, 1645),
        "YOU HAVE AWAKENED\nTHE DARKNESS.",
        fill=(250, 250, 252),
        font=f_big,
        align="center",
    )

    # Canned French translations matching the 6 bubbles so benchmark tests typesetting even offline
    demo_translations = {
        "DON'T MOVE": "NE BOUGE PLUS D'UN SEUL POUCE ! TU M'AS BIEN COMPRIS ?!",
        "THIS AURA": "CETTE AURA... ELLE N'A RIEN DE NORMAL !",
        "THREE HUNDRED": "IL Y A TROIS CENTS ANS, LE PREMIER EMPEREUR SCELLA LA PORTE DES ABYSSES.",
        "IMPOSSIBLE": "IMPOSSIBLE !! ARRÊTEZ-LE TOUT DE SUITE !",
        "RETREAT": "NOUS DEVONS ABSOLUMENT BATTRE EN RETRAITE AVANT LA TOMBÉE DE LA NUIT !",
        "AWAKENED": "TU AS RÉVEILLÉ LES TÉNÈBRES.",
    }
    return np.array(pil), demo_translations


def measure_residual_ink_ratio(cleaned_rgb: np.ndarray, bubbles: list) -> float:
    """
    Estimate percentage of pixels inside uniform cleaned bubbles that still look like high-contrast
    leftover ink (far from bubble bg color inside central 60% of the bubble box).
    Lower is better (0.0% = spotless).
    """
    ratios: List[float] = []
    img_h, img_w = cleaned_rgb.shape[:2]
    for b in bubbles:
        if b.is_complex_bg or b.bubble_kind != "bubble":
            continue
        pad_x = max(2, int(b.w * 0.12))
        pad_y = max(2, int(b.h * 0.12))
        x1 = max(0, b.x + pad_x)
        y1 = max(0, b.y + pad_y)
        x2 = min(img_w, b.x + b.w - pad_x)
        y2 = min(img_h, b.y + b.h - pad_y)
        if x2 <= x1 + 4 or y2 <= y1 + 4:
            continue
        roi = cleaned_rgb[y1:y2, x1:x2].astype(np.float32)
        bg_rgb = np.array([int(b.bg_color[i : i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
        dist = np.linalg.norm(roi - bg_rgb, axis=2)
        ratios.append(float(np.mean(dist > 65.0)) * 100.0)
    return round(float(np.mean(ratios)), 3) if ratios else 0.0


def run_benchmark_on_image(
    name: str,
    img_rgb: np.ndarray,
    source_lang: str,
    target_lang: str,
    canned_translations: dict | None = None,
    use_live_translate: bool = False,
) -> dict:
    t0 = time.perf_counter()
    comic_regions = detect_comic_regions(img_rgb)
    t_det = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    if comic_regions is not None:
        ocr_lines = detect_ocr_lines_in_regions(img_rgb, comic_regions, lang_hint=source_lang)
    else:
        ocr_lines = detect_ocr_lines(img_rgb, lang_hint=source_lang)
    t_ocr = (time.perf_counter() - t1) * 1000.0

    t2 = time.perf_counter()
    raw_bubbles = group_lines_into_bubbles(img_rgb, ocr_lines, comic_regions=comic_regions)
    img_h, img_w = img_rgb.shape[:2]
    bubbles, skipped = filter_bubbles_for_quality(raw_bubbles, img_w=img_w, img_h=img_h, source_lang_hint=source_lang)
    t_grp = (time.perf_counter() - t2) * 1000.0

    # Assign translations (canned for deterministic offline bench, or live translator)
    if bubbles:
        if use_live_translate:
            from translator_service.translator_engine import translate_chapter_bubbles

            _, trs, _ = translate_chapter_bubbles([b.original_text for b in bubbles], source_lang=source_lang, target_lang=target_lang)
            for b, tr in zip(bubbles, trs):
                b.translated_text = tr
        else:
            for b in bubbles:
                matched = None
                if canned_translations:
                    up = b.original_text.upper()
                    for k, v in canned_translations.items():
                        if k in up:
                            matched = v
                            break
                b.translated_text = matched or b.original_text

    t3 = time.perf_counter()
    cleaned_rgb = clean_bubbles_inpaint(img_rgb, bubbles) if bubbles else img_rgb.copy()
    t_clean = (time.perf_counter() - t3) * 1000.0

    residual_pct = measure_residual_ink_ratio(cleaned_rgb, bubbles)

    t4 = time.perf_counter()
    # Support both old signature (2 args) and new multilingual signature (target_lang kwarg)
    try:
        typeset_rgb = render_translated_bubbles_onto_image(cleaned_rgb, bubbles, target_lang=target_lang) if bubbles else cleaned_rgb.copy()
    except TypeError:
        typeset_rgb = render_translated_bubbles_onto_image(cleaned_rgb, bubbles) if bubbles else cleaned_rgb.copy()
    t_type = (time.perf_counter() - t4) * 1000.0

    total_ms = t_det + t_ocr + t_grp + t_clean + t_type
    rss_mb = get_rss_mb()

    # Save side-by-side Original | Cleaned Only | Translated Final
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    gap = np.full((img_h, 12, 3), 24, dtype=np.uint8)
    strip = np.concatenate([img_rgb, gap, cleaned_rgb, gap, typeset_rgb], axis=1)
    out_path = OUT_DIR / f"{name}_compare.png"
    Image.fromarray(strip).save(out_path, optimize=True)

    return {
        "name": name,
        "size": f"{img_w}x{img_h}",
        "regions": len(comic_regions) if comic_regions else 0,
        "ocr_lines": len(ocr_lines),
        "bubbles": len(bubbles),
        "skipped": skipped,
        "residual_ink_pct": residual_pct,
        "detect_ms": round(t_det, 1),
        "ocr_ms": round(t_ocr, 1),
        "group_ms": round(t_grp, 1),
        "clean_ms": round(t_clean, 1),
        "typeset_ms": round(t_type, 1),
        "total_ms": round(total_ms, 1),
        "rss_mb": round(rss_mb, 1),
        "out_path": str(out_path),
    }


def main():
    parser = argparse.ArgumentParser(description="MangaTrack local visual & RAM benchmark (LOW_MEM_MODE=1)")
    parser.add_argument("--synthetic", action="store_true", help="Run built-in synthetic stress page")
    parser.add_argument("--input", type=str, default=None, help="Path to an image file or folder of pages")
    parser.add_argument("--source", type=str, default="auto", help="Source language hint")
    parser.add_argument("--target", type=str, default="fr", help="Target language")
    parser.add_argument("--live-translate", action="store_true", help="Call live translator_engine instead of canned/echo")
    parser.add_argument("--label", type=str, default="run", help="Output filename prefix (e.g. baseline, phase1)")
    args = parser.parse_args()

    results = []
    if args.synthetic or not args.input:
        img_rgb, canned = build_synthetic_stress_page()
        res = run_benchmark_on_image(
            f"{args.label}_synthetic",
            img_rgb,
            source_lang="en",
            target_lang=args.target,
            canned_translations=canned,
            use_live_translate=args.live_translate,
        )
        results.append(res)

    if args.input:
        p = Path(args.input)
        files = [p] if p.is_file() else sorted(
            f for f in p.iterdir() if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        )
        for f in files:
            img_rgb, _ = decode_image_bytes(f.read_bytes())
            res = run_benchmark_on_image(
                f"{args.label}_{f.stem}",
                img_rgb,
                source_lang=args.source,
                target_lang=args.target,
                use_live_translate=args.live_translate,
            )
            results.append(res)

    print("\n=== MangaTrack Local Benchmark (LOW_MEM_MODE=1) ===")
    for r in results:
        print(
            f"[{r['name']}] {r['size']} | regions={r['regions']} lines={r['ocr_lines']} bubbles={r['bubbles']} "
            f"| residual_ink={r['residual_ink_pct']}% | "
            f"det={r['detect_ms']}ms ocr={r['ocr_ms']}ms grp={r['group_ms']}ms "
            f"clean={r['clean_ms']}ms type={r['typeset_ms']}ms TOTAL={r['total_ms']}ms | RSS={r['rss_mb']} MB"
        )
        print(f"  -> {r['out_path']}")


if __name__ == "__main__":
    main()
