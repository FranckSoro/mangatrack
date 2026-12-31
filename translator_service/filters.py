"""
Smart manga/webtoon content filters to keep translations clean and faithful:
- Skips scanlation credit banners (AsuraScans, Discord, TL/PR/CL/RD/TS/QC pages)
- Skips illustrated title logos matching the chapter/series title
- Skips studio & author credit lines (REDICE STUDIO, Original Art, Adaptation, etc.)
- Eliminates stray off-bubble OCR hallucinations (F1, K, stray CJK kanji on English pages, garbled screams)
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from .style_and_inpaint import TextBubble

try:
    import wordninja as _wordninja
except ImportError:
    _wordninja = None

_SHORT_VALID_WORDS = {
    "so", "no", "ok", "oh", "ah", "hm", "eh", "hi", "go", "me", "my", "we", "he",
    "yes", "why", "who", "how", "now", "run", "die", "hey", "huh", "wow", "end",
    "not", "all", "one", "two", "you", "her", "him", "she", "his", "our", "out",
    "off", "bye", "sir", "mad", "bad", "god", "man", "boy", "war", "win", "cut",
    "hit", "get", "let", "see", "say", "ask", "try", "cry", "fly", "bow", "kneel",
}


def _is_known_real_word(word: str) -> bool:
    """Return True if token is a real English word (never drop real words like SPEAK, VICTORY, SO!)."""
    if not word or any(ch.isdigit() for ch in word):
        return False
    w = re.sub(r"[^A-Za-z]", "", word).lower()
    if len(w) < 2:
        return False
    if w in _SHORT_VALID_WORDS:
        return True
    if _wordninja is not None:
        wordcost = getattr(_wordninja.DEFAULT_LANGUAGE_MODEL, "_wordcost", {})
        if wordcost.get(w, 99.0) < 13.5:
            return True
    return False

CREDIT_BRAND_RE = re.compile(
    r"(asurascans?|asuracomic|reaperscans?|flamescans?|luminousscans?|voidscans?|"
    r"mangadex|webtoons?\.com|discord\.gg|patreon\.com|ko-fi\.com|paypal|"
    r"join\s+our\s+discord|"
    r"read\s+(?:only\s+)?(?:at|on)\s+(?:https?://|[a-z0-9-]+\.(?:com|net|org|to|gg|io|me)|asura|reaper|flame|luminous|void|mangadex)|"
    r"recruiting\s+(?:staff|translators?|cleaners?))",
    re.IGNORECASE,
)

SCANLATION_ROLES_RE = re.compile(
    r"\b(TL|PR|CL|RD|TS|QC|TYPESETTER|PROOFREADER|CLEANER|REDRAWER|TRANSLATOR|QUALITY\s*CHECK)\b",
    re.IGNORECASE,
)

STUDIO_AUTHOR_CREDIT_RE = re.compile(
    r"(redice\s*studio|original\s+(?:art|work|story|novel)|"
    r"\badaptation\b.*\b(?:studio|by)\b|\b(?:story|art|illustrated|written|produced)\s+by\b|"
    r"all\s+rights\s+reserved|copyright\s*©|©\s*\d{4})",
    re.IGNORECASE,
)

STOPWORDS = {
    "the", "who", "and", "for", "with", "from", "that", "this", "chapter", "read",
    "online", "scans", "scan", "manga", "manhwa", "manhua", "webtoon", "asura",
    "comic", "comics", "part", "episode", "vol", "volume", "of", "in", "to", "a", "an",
}


def _is_credit_or_role_bubble(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    if CREDIT_BRAND_RE.search(t) or STUDIO_AUTHOR_CREDIT_RE.search(t):
        return True
    # Pure scanlation role badge (e.g. "TL: John", "PR / CL / TS")
    if SCANLATION_ROLES_RE.search(t) and len(t) <= 45:
        return True
    return False


def is_scanlation_credit_page(bubbles: List[TextBubble], img_w: int, img_h: int) -> bool:
    """
    Return True ONLY when the whole page is a dedicated scanlation credit/promo banner
    (start or end of chapter) with essentially zero real story dialogue bubbles.
    A real story page or tall webtoon strip that merely carries a stray watermark
    (e.g. 'ASURASCANSCOM') MUST NEVER be skipped as a credit page — individual watermark
    bubbles are stripped later inside `filter_bubbles_for_quality`.
    """
    if not bubbles:
        return False

    combined = " ".join(b.original_text for b in bubbles)
    has_brand = bool(CREDIT_BRAND_RE.search(combined))
    role_matches = set(m.upper() for m in SCANLATION_ROLES_RE.findall(combined))
    if not has_brand and len(role_matches) < 2:
        return False

    # Count genuine story dialogue bubbles (never treat a page with real dialogue as a credit banner!)
    story_dialogue_count = 0
    for b in bubbles:
        if _is_credit_or_role_bubble(b.original_text):
            continue
        if b.bubble_kind == "bubble":
            alnum_len = len(re.findall(r"[A-Za-zÀ-ÿ0-9\u3040-\u9fff\uac00-\ud7af]", b.original_text or ""))
            if alnum_len >= 4:
                story_dialogue_count += 1

    # Any page with >= 2 real story speech bubbles is a story page (keep dialogue, strip watermark only)
    if story_dialogue_count >= 2:
        return False

    # Tall webtoon story strips (> 2600px) are only credit pages if they have ZERO story bubbles
    is_banner_height = img_h <= max(2400, int(img_w * 2.6))
    if not is_banner_height:
        return story_dialogue_count == 0 and has_brand and len(bubbles) <= 4

    # Short banner/credit card with brand or >= 2 scanlation role tags and <= 1 non-credit bubble
    return True


def is_studio_or_author_credit(text: str) -> bool:
    """Skip author/studio credit footnotes (e.g. 'ORIGINAL ART ... ADAPTATION ... REDICE STUDIO')."""
    return bool(STUDIO_AUTHOR_CREDIT_RE.search(text or ""))


def is_graphic_title_logo(bubble: TextBubble, chapter_title: Optional[str]) -> bool:
    """
    Detect illustrated series title logos (e.g. 'The Martial Genius Who Remembers Everything'
    or a partially OCR'd fragment of it like 'BERS GENIUS') so we leave the logo artwork intact,
    WITHOUT EVER skipping real speech bubbles that happen to mention a word from the title
    (e.g. "I'M ALSO A SPAWN WITH DRAGON BLOOD," in 'My Slain Dragon Bride')!
    """
    if not chapter_title:
        return False

    # A clean speech bubble with dialogue is NEVER an illustrated cover/title logo!
    if bubble.bubble_kind == "bubble" and not bubble.is_complex_bg:
        return False

    # Dialogue sentences (punctuation, pronouns, contractions) are real speech/narration, not logos
    raw_txt = bubble.original_text or ""
    if re.search(r"[?,!]|(?:\b(?:i'm|i've|i'll|you|your|we|they|she|he|don't|can't|won't|also|because|actually)\b)", raw_txt, re.IGNORECASE):
        return False

    title_words = {
        w.lower()
        for w in re.findall(r"[A-Za-zÀ-ÿ]{3,}", chapter_title)
        if w.lower() not in STOPWORDS
    }
    if not title_words:
        return False

    bubble_words = [
        w.lower()
        for w in re.findall(r"[A-Za-zÀ-ÿ]{3,}", raw_txt)
        if w.lower() not in STOPWORDS
    ]
    if not bubble_words:
        return False

    exact_matches = sum(1 for w in bubble_words if w in title_words)
    # Also catch partial OCR matches of stylized title words (e.g. "remembers" -> "bers", "genius" -> "geni")
    partial_matches = 0
    for bw in bubble_words:
        if len(bw) >= 4 and any(bw in tw or tw in bw for tw in title_words):
            partial_matches += 1

    match_ratio = max(exact_matches, partial_matches) / max(1, len(bubble_words))
    # 1) Multi-word match (>= 2 matching title words)
    if exact_matches >= 2 and match_ratio >= 0.5:
        return True
    if partial_matches >= 2 and match_ratio >= 0.65 and (bubble.is_complex_bg or bubble.bubble_kind == "free_text"):
        return True
    # 2) Illustrated cover title split by OCR into 1-word fragments (e.g. "GENIUS" and "BERS" from
    #    "The Martial Genius Who Remembers Everything"): skip single/double title fragments floating
    #    on complex artwork (NEVER skips clean white dialogue bubbles!).
    if (bubble.bubble_kind == "free_text" or bubble.is_complex_bg) and len(bubble_words) <= 2:
        if (exact_matches >= 1 or partial_matches >= 1) and match_ratio >= 0.99:
            # Guard: must be a distinctive title fragment (>= 4 chars) with no sentence-ending period
            if all(len(bw) >= 4 for bw in bubble_words) and "." not in raw_txt:
                return True
    return False


def _is_script_mismatch_hallucination(text: str, dominant_lang: str) -> bool:
    """Drop stray CJK/Hangul 1-3 char hallucinations on a Latin (English/French/etc.) page."""
    if dominant_lang not in ("en", "fr", "es", "de", "it", "pt"):
        return False
    t = text.strip()
    cjk_hangul = len(re.findall(r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]", t))
    latin = len(re.findall(r"[A-Za-zÀ-ÿ]", t))
    if cjk_hangul > 0 and latin == 0 and cjk_hangul <= 3:
        return True
    return False


def _is_garbled_non_word(text: str, avg_conf: float, is_speech_bubble: bool = False) -> bool:
    """Catch garbled OCR misreads of jagged hand-drawn screams (e.g. 'MAAAROHL', 'Anmil') without ever dropping real words."""
    t = re.sub(r"[^A-Za-zÀ-ÿ\s'-]", "", text).strip()
    if not t:
        return True
    words = t.split()
    if len(words) == 1:
        w = words[0]
        # Never drop a recognized real word (e.g. 'SPEAK.', 'VICTORY', 'SO...', 'SILENCE')!
        if _is_known_real_word(w):
            return False
        # Single unknown/gibberish word with low confidence
        conf_floor = 0.65 if is_speech_bubble else 0.78
        if avg_conf < conf_floor and len(w) <= 10:
            return True
        # Weird consonant cluster / repeated-letter scream gibberish with moderate confidence
        if avg_conf < 0.88 and re.search(r"([A-Za-z])\1\1", w) and len(w) >= 6:
            # Allow common recognizable comic screams only if high confidence
            if not re.match(r"^(A+H+|A+R+G+H+|G+A+H+|U+G+H+|N+O+|W+H+A+T+|H+M+|S+T+O+P+)$", w, re.IGNORECASE):
                return True
    return False


def filter_bubbles_for_quality(
    bubbles: List[TextBubble],
    img_w: int,
    img_h: int,
    source_lang_hint: str = "auto",
    chapter_title: Optional[str] = None,
    skip_free_text: bool = False,
) -> Tuple[List[TextBubble], Optional[str]]:
    """
    Apply all pro-quality filters before inpainting & translation.
    Returns (filtered_bubbles, skipped_reason).
    """
    if not bubbles:
        return [], None

    # 1. Whole-page scanlation credit banner check
    if is_scanlation_credit_page(bubbles, img_w, img_h):
        return [], "credit_page"

    # Estimate dominant page script from high-confidence bubbles
    latin_count = sum(
        1 for b in bubbles
        if len(re.findall(r"[A-Za-zÀ-ÿ]", b.original_text)) >= 3
    )
    dominant_lang = source_lang_hint if source_lang_hint != "auto" else ("en" if latin_count >= max(1, len(bubbles) * 0.4) else "auto")

    kept: List[TextBubble] = []
    for idx, b in enumerate(bubbles):
        txt = b.original_text.strip()
        avg_conf = (
            sum(l.confidence for l in b.lines) / len(b.lines)
            if b.lines else 1.0
        )

        # Skip stray credit/watermark lines inside story pages
        if CREDIT_BRAND_RE.search(txt):
            continue

        # Skip author / studio credit blocks (e.g. REDICE STUDIO)
        if is_studio_or_author_credit(txt):
            continue

        # Skip illustrated series title logos
        if is_graphic_title_logo(b, chapter_title):
            continue

        # Skip isolated CJK/Hangul hallucinations on English/Latin pages (e.g. stray '花')
        if _is_script_mismatch_hallucination(txt, dominant_lang):
            continue

        # User opted to translate ONLY speech bubbles (ignore floating SFX / artwork titles)
        if skip_free_text and b.bubble_kind == "free_text":
            continue

        # Strict quality gate for floating text outside confirmed speech bubbles (eliminates F1, K, 10, etc.)
        # Confirmed speech bubbles (even dark/textured ones!) must NEVER drop real short words like "SO...", "NO!", "YES".
        is_bubble = (b.bubble_kind == "bubble")
        if not is_bubble:
            alnum_len = len(re.findall(r"[A-Za-zÀ-ÿ0-9\u3040-\u9fff\uac00-\ud7af]", txt))
            if alnum_len <= 3 and not (_is_known_real_word(txt) and avg_conf >= 0.72):
                continue
            if _is_garbled_non_word(txt, avg_conf, is_speech_bubble=False):
                continue
        else:
            # Inside confirmed speech bubbles, only drop 1-char junk or garbled non-words
            alnum_len = len(re.findall(r"[A-Za-zÀ-ÿ0-9\u3040-\u9fff\uac00-\ud7af]", txt))
            if alnum_len <= 1 and not re.search(r"[?!]", txt):
                continue
            if _is_garbled_non_word(txt, avg_conf, is_speech_bubble=True):
                continue

        b.id = len(kept) + 1
        kept.append(b)

    return kept, None
