"""
Core OCR/Bubble dataclasses, color space primitives, and ephemeral RAM-only image codecs.
"""
from __future__ import annotations

import base64
import io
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
    text_color: str = "#141418"
    bg_color: str = "#FFFFFF"
    stroke_color: Optional[str] = None
    is_complex_bg: bool = False
    bubble_kind: str = "bubble"  # "bubble" | "free_text"
    bubble_shape: str = "round"  # "round" | "rect" | "spiky" | "cloud" | "free"
    tone: str = "dialogue"       # "dialogue" | "thought" | "shout" | "narration" | "whisper" | "system"
    bg_mode: str = "solid"       # "solid" | "gradient" | "complex"
    angle_deg: float = 0.0
    shadow_color: Optional[str] = None
    gradient_bottom_color: Optional[str] = None
    is_bold: bool = False
    font_weight: int = 700
    is_uppercase: bool = False
    is_italic: bool = False
    is_shouting: bool = False
    is_vertical: bool = False
    align: str = "center"
    avg_line_h: float = 24.0
    font_scale: float = 1.0
    parent_bubble_box: Optional[Tuple[int, int, int, int]] = None
    full_bubble_box: Optional[Tuple[int, int, int, int]] = None
    is_partitioned_lobe: bool = False
    parent_text_box: Optional[Tuple[int, int, int, int]] = None
    lines: List[OCRLine] = field(default_factory=list)


def _is_vivid_color_hex(hex_color: str, min_max_channel: int = 75) -> bool:
    """Return True only for genuinely saturated ink colors (never near-black #141620 or JPEG gray!)."""
    try:
        h = (hex_color or "").lstrip("#")
        if len(h) != 6:
            return False
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        c_min, c_max = min(r, g, b), max(r, g, b)
        sat = (c_max - c_min) / (c_max + 1e-5)
        return sat > 0.30 and c_max > min_max_channel
    except ValueError:
        return False


def _rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _luminance(rgb: np.ndarray) -> float:
    return float(0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2])


def _color_distance(c1: np.ndarray, c2: np.ndarray) -> float:
    diff = c1.astype(np.float32) - c2.astype(np.float32)
    return float(np.sqrt(np.sum(diff * diff)))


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
    """
    Decode raw image bytes into RGB NumPy array. Returns (img_rgb, was_resized).
    Uses C++ OpenCV `imdecode` + `INTER_AREA` decimation (~3.5x faster than PIL Lanczos
    with alias-free area averaging), falling back to Pillow for exotic formats (AVIF/GIF).
    """
    buf = np.frombuffer(raw_bytes, dtype=np.uint8)
    bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size > 0 else None
    if bgr is not None:
        h, w = bgr.shape[:2]
        was_resized = False
        if w > max_width:
            ratio = max_width / float(w)
            new_h = max(1, int(h * ratio))
            bgr = cv2.resize(bgr, (max_width, new_h), interpolation=cv2.INTER_AREA)
            was_resized = True
        return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), was_resized

    pil_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    was_resized = False
    if pil_img.width > max_width:
        ratio = max_width / float(pil_img.width)
        new_h = max(1, int(pil_img.height * ratio))
        pil_img = pil_img.resize((max_width, new_h), Image.Resampling.LANCZOS)
        was_resized = True
    return np.array(pil_img), was_resized
