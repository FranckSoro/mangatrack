"""
Neural inpainting using Carve/LaMa-ONNX (big-lama exported to ONNX).
Runs purely on onnxruntime (no PyTorch required!) on cropped 512x512 patches around
floating text over complex artwork, cleanly reconstructing panel borders, speed lines,
hair, and gradients with zero blurry OpenCV blobs.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import requests

logger = logging.getLogger(__name__)

from .runtime_config import ONNX_INTER_THREADS, ONNX_INTRA_THREADS, ONNX_MEM_ARENA

LAMA_URL = "https://huggingface.co/Carve/LaMa-ONNX/resolve/main/lama_fp32.onnx"
DEFAULT_MODEL_PATH = Path(__file__).resolve().parent / "models" / "lama_fp32.onnx"

_lock = threading.Lock()
_infer_lock = threading.Lock()
_session = None
_load_failed = False


def _ensure_model_file() -> Optional[Path]:
    """Ensure lama_fp32.onnx is present locally (downloads once on demand if enabled)."""
    model_path = Path(os.getenv("LAMA_MODEL_PATH", str(DEFAULT_MODEL_PATH)))
    if model_path.exists() and model_path.stat().st_size > 50 * 1024 * 1024:
        return model_path

    if os.getenv("DISABLE_LAMA_INPAINT", "").lower() in ("1", "true", "yes"):
        return None

    try:
        model_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = model_path.with_suffix(".onnx.part")
        logger.info("Downloading LaMa-ONNX model to %s ...", model_path)
        with requests.get(LAMA_URL, stream=True, timeout=60, allow_redirects=True) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
        tmp_path.replace(model_path)
        logger.info("LaMa-ONNX model ready (%s)", model_path)
        return model_path
    except Exception as exc:
        logger.warning("Failed to download LaMa-ONNX model (%s); will fallback to OpenCV.", exc)
        return None


def get_lama_session():
    """Thread-safe lazy singleton for LaMa ONNXRuntime session."""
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

        model_path = _ensure_model_file()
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
            # Keep memory arena disabled on 2GB Vercel containers; enable on local/VPS for speed
            opts.enable_cpu_mem_arena = ONNX_MEM_ARENA
            opts.enable_mem_pattern = ONNX_MEM_ARENA
            opts.intra_op_num_threads = ONNX_INTRA_THREADS
            opts.inter_op_num_threads = ONNX_INTER_THREADS
            _session = ort.InferenceSession(str(model_path), sess_options=opts, providers=providers)
            logger.info("LaMa-ONNX loaded with providers: %s", _session.get_providers())
            return _session
        except Exception as exc:
            logger.warning("Could not initialize LaMa-ONNX session (%s).", exc)
            _load_failed = True
            return None


def _run_lama_patch(session, patch_rgb: np.ndarray, patch_mask: np.ndarray) -> np.ndarray:
    """Run LaMa-ONNX on a single square crop (resized to 512x512) and return reconstructed RGB patch."""
    orig_h, orig_w = patch_rgb.shape[:2]

    img_512 = cv2.resize(patch_rgb, (512, 512), interpolation=cv2.INTER_AREA)
    mask_512 = cv2.resize(patch_mask, (512, 512), interpolation=cv2.INTER_NEAREST)
    mask_bin = (mask_512 > 127).astype(np.float32)

    img_tensor = np.transpose(img_512.astype(np.float32) / 255.0, (2, 0, 1))[None, ...]  # [1, 3, 512, 512]
    mask_tensor = mask_bin[None, None, ...]  # [1, 1, 512, 512]

    inputs = session.get_inputs()
    feed = {}
    for inp in inputs:
        if "mask" in inp.name.lower() or (len(inp.shape) == 4 and inp.shape[1] == 1):
            feed[inp.name] = mask_tensor
        else:
            feed[inp.name] = img_tensor

    out = session.run(None, feed)[0]  # [1, 3, 512, 512]
    out_img = np.transpose(out[0], (1, 2, 0))
    if float(np.max(out_img)) <= 1.5:
        out_img = out_img * 255.0
    out_img = np.clip(out_img, 0, 255).astype(np.uint8)

    if (orig_w, orig_h) != (512, 512):
        out_img = cv2.resize(out_img, (orig_w, orig_h), interpolation=cv2.INTER_CUBIC)
    return out_img


def inpaint_with_lama(img_rgb: np.ndarray, mask: np.ndarray) -> Optional[np.ndarray]:
    """
    Inpaint masked artwork regions using LaMa-ONNX on local context crops around each masked cluster.
    Preserves all unmasked artwork pixels 100% untouched.
    Returns None if LaMa is unavailable so caller can fallback cleanly.
    """
    session = get_lama_session()
    if session is None:
        return None

    if np.count_nonzero(mask) == 0:
        return img_rgb.copy()

    img_h, img_w = img_rgb.shape[:2]
    result = img_rgb.copy()

    # Group nearby masked lines of the SAME text block into ONE LaMa call (55x55 prevents
    # splitting a 4-line block into 4 slow separate LaMa inferences on 2-vCPU VPS!)
    group_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (55, 55))
    grouped = cv2.dilate((mask > 0).astype(np.uint8) * 255, group_kernel, iterations=1)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)

    # Serialize heavy LaMa inferences (1 at a time) so 2 concurrent lightweight OCR/scan threads
    # NEVER double-allocate LaMa tensors and push a 2 GB VPS into swap thrashing!
    with _infer_lock:
        for label in range(1, num_labels):
            rx = int(stats[label, cv2.CC_STAT_LEFT])
            ry = int(stats[label, cv2.CC_STAT_TOP])
            rw = int(stats[label, cv2.CC_STAT_WIDTH])
            rh = int(stats[label, cv2.CC_STAT_HEIGHT])
            if rw <= 0 or rh <= 0:
                continue

            # Tight square context crop preserving native sharpness (at least 512x512 or 1.45x region max dim)
            cx = rx + rw // 2
            cy = ry + rh // 2
            side = max(512, int(max(rw, rh) * 1.45))
            side = min(side, max(img_w, img_h))

            x1 = max(0, cx - side // 2)
            y1 = max(0, cy - side // 2)
            x2 = min(img_w, x1 + side)
            y2 = min(img_h, y1 + side)
            x1 = max(0, x2 - side)
            y1 = max(0, y2 - side)

            patch_rgb = result[y1:y2, x1:x2]
            patch_mask = mask[y1:y2, x1:x2]
            if np.count_nonzero(patch_mask) == 0:
                continue

            reconstructed = _run_lama_patch(session, patch_rgb, patch_mask)

            # Blend reconstructed pixels strictly inside the mask with crisp 1px feather (no muddy halo)
            alpha = cv2.GaussianBlur((patch_mask > 0).astype(np.float32), (3, 3), 0)
            alpha = np.clip(alpha * 1.30, 0.0, 1.0)[..., None]
            blended = (reconstructed.astype(np.float32) * alpha + patch_rgb.astype(np.float32) * (1.0 - alpha))
            result[y1:y2, x1:x2] = np.clip(blended, 0, 255).astype(np.uint8)

    return result
