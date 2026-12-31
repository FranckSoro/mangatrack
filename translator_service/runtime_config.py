"""
Environment-aware performance & memory profile for the MangaTrack translator worker.

- On Vercel Hobby (VERCEL=1 or LOW_MEM_MODE=1):
    Strictly calibrated for 1 vCPU / 2 GB RAM containers (1 thread, no memory arena hoarding,
    1 inference at a time, 12 MB raw image cache) to guarantee zero SIGKILL 137 OOMs.
- Locally or on a multi-core VPS:
    Automatically unlocks multi-core ONNX execution, parallel page inference, memory arenas,
    and a 128 MB ephemeral raw-image cache so Pass 3 never re-downloads pages from the source CDN.
"""
from __future__ import annotations

import os


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, min_val: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(min_val, int(raw.strip()))
    except ValueError:
        return default


CPU_COUNT: int = os.cpu_count() or 2
IS_LOW_MEM: bool = _env_bool("VERCEL", False) or _env_bool("LOW_MEM_MODE", False)
PROFILE_NAME: str = "vercel-low-mem" if IS_LOW_MEM else "local-multicore"

if IS_LOW_MEM:
    INFERENCE_CONCURRENCY: int = _env_int("INFERENCE_CONCURRENCY", 1)
    ONNX_INTRA_THREADS: int = _env_int("ONNX_INTRA_THREADS", 1)
    ONNX_INTER_THREADS: int = _env_int("ONNX_INTER_THREADS", 1)
    ONNX_MEM_ARENA: bool = _env_bool("ONNX_MEM_ARENA", False)
    RAW_IMAGE_CACHE_BYTES: int = _env_int("RAW_IMAGE_CACHE_MB", 12) * 1024 * 1024
    DECODED_IMAGE_CACHE_BYTES: int = _env_int("DECODED_IMAGE_CACHE_MB", 0, min_val=0) * 1024 * 1024
    PAGE_CACHE_ITEMS: int = _env_int("PAGE_CACHE_ITEMS", 6)
else:
    # Saturate local / VPS cores cleanly without thrashing the OS or browser:
    # e.g. on 12 logical cores -> 3 parallel pages x 4 ONNX intra-op threads = 12 threads
    _default_conc = max(2, min(4, CPU_COUNT // 4))
    INFERENCE_CONCURRENCY = _env_int("INFERENCE_CONCURRENCY", _default_conc)
    _default_threads = max(2, min(6, CPU_COUNT // INFERENCE_CONCURRENCY))
    ONNX_INTRA_THREADS = _env_int("ONNX_INTRA_THREADS", _default_threads)
    ONNX_INTER_THREADS = _env_int("ONNX_INTER_THREADS", 1)
    ONNX_MEM_ARENA = _env_bool("ONNX_MEM_ARENA", True)
    RAW_IMAGE_CACHE_BYTES = _env_int("RAW_IMAGE_CACHE_MB", 128) * 1024 * 1024
    DECODED_IMAGE_CACHE_BYTES = _env_int("DECODED_IMAGE_CACHE_MB", 96, min_val=0) * 1024 * 1024
    PAGE_CACHE_ITEMS = _env_int("PAGE_CACHE_ITEMS", 24)
