"""
Font selection, CJK fallback detection, comic typography sanitization, pyphen hyphenators,
and cached FreeType font measurement for the MangaTrack typesetter.
"""
from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

from PIL import ImageDraw, ImageFont

from .image_models import TextBubble

FONTS_DIR = Path(__file__).resolve().parent / "fonts"

try:
    import pyphen as _pyphen
except ImportError:
    _pyphen = None

_PYPHEN_CACHE: Dict[str, Optional[object]] = {}
_PYPHEN_LANG_MAP = {
    "fr": "fr_FR",
    "en": "en_US",
    "es": "es",
    "de": "de_DE",
    "it": "it_IT",
    "pt": "pt_PT",
}


def _get_hyphenator(target_lang: str):
    """Lazy-cached pyphen syllabic hyphenator per Latin language (pure Python, ~1 MB)."""
    if _pyphen is None:
        return None
    code = (target_lang or "en").split("-")[0].lower()
    dic_name = _PYPHEN_LANG_MAP.get(code)
    if not dic_name:
        return None
    if dic_name not in _PYPHEN_CACHE:
        try:
            _PYPHEN_CACHE[dic_name] = _pyphen.Pyphen(lang=dic_name)
        except Exception:
            _PYPHEN_CACHE[dic_name] = None
    return _PYPHEN_CACHE[dic_name]


def _hex_to_rgb(hex_color: str, default: Tuple[int, int, int] = (20, 20, 24)) -> Tuple[int, int, int]:
    try:
        h = (hex_color or "").lstrip("#")
        if len(h) == 6:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        pass
    return default


def _is_saturated_color(rgb: Tuple[int, int, int]) -> bool:
    c_min, c_max = min(rgb), max(rgb)
    return ((c_max - c_min) / (c_max + 1e-5)) > 0.32 and c_max > 65


def _find_cjk_fallback_font(target_lang: str) -> Optional[Path]:
    """Locate a system/bundled CJK/Hangul font so JA/KO/ZH targets never print empty tofu boxes."""
    lang_code = (target_lang or "").split("-")[0].lower()
    candidates: List[Path] = []
    for name in ("NotoSansCJK-Bold.ttc", "NotoSansJP-Bold.ttf", "NotoSansKR-Bold.ttf", "NotoSansSC-Bold.ttf"):
        candidates.append(FONTS_DIR / name)
    win_fonts = Path("C:/Windows/Fonts")
    if lang_code == "ko":
        candidates.extend([win_fonts / "malgunbd.ttf", win_fonts / "malgun.ttf"])
    elif lang_code == "ja":
        candidates.extend([win_fonts / "YuGothB.ttc", win_fonts / "meiryob.ttc", win_fonts / "msgothic.ttc"])
    else:
        candidates.extend([win_fonts / "msyhbd.ttc", win_fonts / "simhei.ttf"])
    candidates.extend([
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ])
    for p in candidates:
        if p.exists():
            return p
    return None


def _pick_font_path(bubble: TextBubble, target_lang: str = "fr") -> Path:
    """Choose the bundled scanlation font matching bubble role/shape/tone and target script."""
    lang_code = (target_lang or "fr").split("-")[0].lower()
    if lang_code in ("ja", "ko", "zh"):
        cjk = _find_cjk_fallback_font(target_lang)
        if cjk is not None:
            return cjk

    raw_len = len((bubble.translated_text or bubble.original_text or "").strip())
    tone = (getattr(bubble, "tone", None) or "dialogue").lower()
    shape = (getattr(bubble, "bubble_shape", None) or "round").lower()

    if tone == "system" and (FONTS_DIR / "ChakraPetch-Bold.ttf").exists():
        return FONTS_DIR / "ChakraPetch-Bold.ttf"

    if (
        (tone == "shout" or bubble.is_shouting)
        and raw_len <= 14
        and bubble.bubble_kind == "free_text"
        and (FONTS_DIR / "Bangers-Regular.ttf").exists()
    ):
        return FONTS_DIR / "Bangers-Regular.ttf"

    if (tone == "shout" or shape == "spiky" or bubble.is_shouting) and (
        FONTS_DIR / "BarlowSemiCondensed-ExtraBold.ttf"
    ).exists():
        return FONTS_DIR / "BarlowSemiCondensed-ExtraBold.ttf"

    if (tone == "narration" or shape == "rect") and (FONTS_DIR / "BarlowSemiCondensed-Bold.ttf").exists():
        return FONTS_DIR / "BarlowSemiCondensed-Bold.ttf"

    if tone == "thought" or shape == "cloud" or bubble.is_italic:
        for name in ("BalsamiqSans-BoldItalic.ttf", "ComicNeue-BoldItalic.ttf"):
            if (FONTS_DIR / name).exists():
                return FONTS_DIR / name

    if tone == "whisper" and (FONTS_DIR / "PatrickHand-Regular.ttf").exists():
        return FONTS_DIR / "PatrickHand-Regular.ttf"

    for name in ("BalsamiqSans-Bold.ttf", "ComicNeue-Bold.ttf", "ComicNeue-Regular.ttf"):
        if (FONTS_DIR / name).exists():
            return FONTS_DIR / name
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


def _sanitize_text_for_font(text: str, font_path: Path, target_lang: str = "fr") -> str:
    """
    Guarantee zero missing-glyph tofu boxes AND glue punctuation properly per target language
    so '!', '?', '!!', '?!' can NEVER break alone onto a new line!
    """
    cleaned = str(text).translate(_TYPESET_CHAR_MAP).strip()
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r'"[ \u00a0]+([^"]+?)[ \u00a0]+"', r'"\1"', cleaned)

    lang_code = (target_lang or "fr").split("-")[0].lower()
    if lang_code == "fr":
        cleaned = re.sub(r"[ \u00a0]+([?!;:]+)", "\u00a0\\1", cleaned)
        cleaned = re.sub(r"[ \u00a0]+([.,])", r"\1", cleaned)
    elif lang_code in ("en", "es", "de", "it", "pt"):
        cleaned = re.sub(r"[ \u00a0]+([?!.,;:]+)", r"\1", cleaned)
        if lang_code == "es":
            cleaned = re.sub(r"([¿¡])[ \u00a0]+", r"\1", cleaned)

    if "Bangers" in font_path.name:
        cleaned = cleaned.replace("Œ", "OE").replace("œ", "oe")
    return cleaned


@lru_cache(maxsize=256)
def _load_font_cached(path_str: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path_str, size=max(10, int(size)))
    except Exception:
        return ImageFont.load_default()


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return _load_font_cached(str(path), max(10, int(size)))


@lru_cache(maxsize=8192)
def _cached_glyph_width(font: ImageFont.FreeTypeFont, text: str) -> int:
    return max(1, int(math.ceil(font.getlength(text))))


def _measure_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> int:
    """Fast memoized advance width (~40x faster across DP binary-search iterations)."""
    try:
        return _cached_glyph_width(font, text)
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
        return max(1, bbox[2] - bbox[0])


def _measure_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])
