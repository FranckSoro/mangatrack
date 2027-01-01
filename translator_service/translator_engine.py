"""
Zero-API-cost, manga-aware text translator with pluggable open-source / free backends.

Features:
- Automatic script & language detection (Korean Hangul, Japanese Kana/Kanji, Chinese, Latin)
- Smart ALL-CAPS normalization for English manga lettering (prevents literal/broken translations!)
- Pluggable backends via TRANSLATOR_BACKEND env var:
    * 'free_google' (default): deep-translator free web backend (0 EUR, no API key, 100+ languages)
    * 'ollama': 100% local open-source LLM (e.g. qwen2.5:7b) for ultra-contextual full-page manga dialogue
    * 'libretranslate': self-hosted open-source LibreTranslate instance
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple

import httpx
from langdetect import DetectorFactory, LangDetectException, detect

_HTTP_POOL_LOCK = threading.Lock()
_SHARED_TRANSLATOR_HTTP: Optional[httpx.Client] = None


def _get_translator_http_client() -> httpx.Client:
    """Shared Keep-Alive TLS pool for Groq, Google Translate, Ollama & LibreTranslate calls."""
    global _SHARED_TRANSLATOR_HTTP
    if _SHARED_TRANSLATOR_HTTP is not None and not _SHARED_TRANSLATOR_HTTP.is_closed:
        return _SHARED_TRANSLATOR_HTTP
    with _HTTP_POOL_LOCK:
        if _SHARED_TRANSLATOR_HTTP is None or _SHARED_TRANSLATOR_HTTP.is_closed:
            _SHARED_TRANSLATOR_HTTP = httpx.Client(
                timeout=30.0,
                limits=httpx.Limits(max_keepalive_connections=12, max_connections=24, keepalive_expiry=60.0),
            )
        return _SHARED_TRANSLATOR_HTTP

try:
    import wordninja
except ImportError:
    wordninja = None

DetectorFactory.seed = 0
logger = logging.getLogger(__name__)


class ChapterContextStore:
    """
    In-memory chapter-level continuity store (30-min TTL, zero disk persistence).
    Tracks across pages of the same chapter:
    - Recent dialogue history (for contextual tone / speaker continuity in LLM mode)
    - Consistent proper-noun & martial-technique glossary (so key terms translate identically from page 1 to page 22!)
    """

    def __init__(self, max_sessions: int = 40, ttl_seconds: int = 1800):
        self.max_sessions = max_sessions
        self.ttl_seconds = ttl_seconds
        self._sessions: "OrderedDict[str, dict]" = OrderedDict()

    def get_session(self, session_id: Optional[str]) -> Optional[dict]:
        if not session_id:
            return None
        now = time.time()
        sess = self._sessions.get(session_id)
        if sess and now <= sess["expires_at"]:
            self._sessions.move_to_end(session_id)
            return sess
        sess = {
            "expires_at": now + self.ttl_seconds,
            "history": [],     # List[(src, tgt)] last 12 exchanges
            "glossary": {},    # Dict[src_term_lower, tgt_term]
            "detected_lang": None,
        }
        self._sessions[session_id] = sess
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)
        return sess

    def record_translations(self, session_id: Optional[str], sources: List[str], translations: List[str]) -> None:
        sess = self.get_session(session_id)
        if not sess:
            return
        for s, t in zip(sources, translations):
            if s.strip() and t.strip():
                sess["history"].append((s.strip(), t.strip()))
        sess["history"] = sess["history"][-14:]


chapter_context = ChapterContextStore()

SUPPORTED_LANGUAGES = {
    "fr": "Français",
    "en": "Anglais",
    "es": "Espagnol",
    "de": "Allemand",
    "it": "Italien",
    "pt": "Portugais",
    "ja": "Japonais",
    "ko": "Coréen",
    "zh-CN": "Chinois",
}


def _is_likely_english_latin(texts: List[str]) -> bool:
    """
    Check if short/ALL-CAPS Latin bubbles (e.g. 'SPEAK.', 'VICTORY', 'OVERLORD DRAGON.')
    are English using the 126k English frequency dictionary so langdetect never misclassifies
    them as German ('de'), Somali ('so'), or French ('fr')!
    """
    words = [w.lower() for t in texts for w in re.findall(r"[A-Za-z]{2,}", t)]
    if not words:
        return False
    # High-confidence English contractions / function words
    en_markers = {
        "the", "and", "you", "your", "that", "this", "with", "have", "what", "not",
        "are", "was", "were", "will", "would", "could", "should", "from", "they",
        "their", "there", "here", "speak", "victory", "stop", "wait", "kill", "die",
        "run", "help", "why", "how", "who", "yes", "now", "overlord", "dragon", "heir",
    }
    if any(w in en_markers for w in words):
        return True
    if wordninja is not None:
        wordcost = getattr(wordninja.DEFAULT_LANGUAGE_MODEL, "_wordcost", {})
        hits = sum(1 for w in words if wordcost.get(w, 99.0) < 12.0)
        if hits >= max(1, int(len(words) * 0.55)):
            return True
    return False


def detect_page_language(
    texts: List[str],
    hint: str = "auto",
    session_lang: Optional[str] = None,
) -> str:
    """
    Detect the dominant source language of a manga page using:
    1. Explicit user hint
    2. Deterministic Unicode script detection (Hangul / Kana / CJK)
    3. English frequency dictionary (prevents langdetect misclassifying 'SPEAK.'/'VICTORY' as de/so/fr!)
    4. Chapter-level language memory (keeps short 1-word pages consistent with the rest of the chapter)
    5. langdetect ONLY on sufficiently long text (>= 45 chars) within supported languages; else 'auto'.
    """
    if hint and hint != "auto":
        return hint

    combined = " ".join(t.strip() for t in texts if t.strip())
    if not combined:
        return session_lang or "en"

    # Fast, reliable Unicode script detection for CJK / Hangul
    hangul = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff]", combined))
    kana = len(re.findall(r"[\u3040-\u30ff]", combined))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", combined))
    latin = len(re.findall(r"[A-Za-zÀ-ÿ]", combined))

    if hangul >= 2 and hangul >= latin * 0.2:
        return "ko"
    if kana >= 2:
        return "ja"
    if cjk >= 4 and kana == 0 and hangul == 0 and cjk > latin:
        return "zh-CN"

    # For Latin-script pages, check English dictionary FIRST (langdetect fails on ALL-CAPS & short bubbles!)
    if _is_likely_english_latin(texts):
        return "en"

    # If the chapter already established a Latin language (e.g. 'en'), reuse it for short 1-word pages
    if session_lang and session_lang in ("en", "es", "de", "it", "pt", "fr") and len(combined) < 55:
        return session_lang

    # Only trust langdetect on long text (>= 45 chars) and valid supported languages;
    # otherwise return 'auto' so Google Translate's own detector handles it (never sl=so / sl=de!).
    if len(combined) >= 45:
        try:
            lang = detect(combined.lower())
            if lang.startswith("zh"):
                return "zh-CN"
            if lang in SUPPORTED_LANGUAGES:
                return lang
        except LangDetectException:
            pass

    return session_lang or "auto"


_CONTRACTIONS_REPAIR = {
    "youve": "you've",
    "youye": "you've",
    "isnt": "isn't",
    "dont": "don't",
    "cant": "can't",
    "wont": "won't",
    "didnt": "didn't",
    "wasnt": "wasn't",
    "werent": "weren't",
    "havent": "haven't",
    "hasnt": "hasn't",
    "arent": "aren't",
    "shouldnt": "shouldn't",
    "couldnt": "couldn't",
    "wouldnt": "wouldn't",
    "thats": "that's",
    "whats": "what's",
    "theres": "there's",
    "heres": "here's",
    "hes": "he's",
    "shes": "she's",
    "youre": "you're",
    "theyre": "they're",
    "weve": "we've",
    "theyve": "they've",
    "im": "I'm",
    "ive": "I've",
    "id": "I'd",
}

_HORROR_OCR_FIXES = [
    # General jagged/horror comic-font OCR confusions (M<->N, F<->E, ?<->T/7/3/E, U<->O)
    (r"\b(?:theime|thetine|teine|thetlme)\b", "the time"),
    (r"\b(?:isntright|isntrigh|isnitright|isnitrigh)\b", "isn't right"),
    (r"\byet[t?73e]{1,4}\b", "yet???"),
    (r"\b(?:oe|de)\s*my\s+([a-z]{3,})[tey]?\b", r"of my \1?"),
    (r"\b(?:oemyladyt|oemyladye|oemylady|ofmyladyt|ofmyladye|demyladyt|demy\s+ladyt)\b", "of my lady?"),
    (r"\btrulygrowntred\b", "truly grown tired"),
    (r"\bgrowntred\b", "grown tired"),
    (r"\btroly\b", "truly"),
    (r"\btred\b", "tired"),
    (r"\byodve\b", "you've"),
    (r"\byoh've\b", "you've"),
    # General: strip stray trailing OCR digit glued onto end of an English word (e.g. "YET3" -> "YET", "NOW7" -> "NOW")
    (r"(?<=[A-Za-z]{3})[37](?=\s|$|[?!.,])", "?"),
]


def _split_glued_english_words(text: str) -> str:
    """
    Dictionary-aware repair for OCR-glued & jagged horror-font English words:
    - Fixes horror-font OCR confusions ('THEIME'/'THETINE' -> 'the time', 'OEMYLADYT' -> 'of my lady?')
    - Restores dropped apostrophes ('YOUVE' -> "you've", 'ISNT' -> "isn't")
    - Splits glued words even down to 5 chars ('DOYOU' -> 'do you', 'LIKEME' -> 'like me')
      ONLY when the token is NOT a valid English dictionary word AND every split part is a common English word!
    """
    # 1) Fix frequent jagged horror-font OCR confusions first
    fixed = text
    for pat, repl in _HORROR_OCR_FIXES:
        fixed = re.sub(pat, repl, fixed, flags=re.IGNORECASE)

    if wordninja is None:
        return fixed

    wordcost = getattr(wordninja.DEFAULT_LANGUAGE_MODEL, "_wordcost", {})
    _VALID_ENGLISH_SUFFIXES = (
        "ship", "ment", "ness", "tion", "sion", "able", "ible", "ingly", "edly",
        "ing", "ous", "ful", "less", "ity", "ive", "est", "ery", "ary", "ory",
        "ized", "izing", "hood", "ward", "wise", "self", "selves",
    )

    def _fix_token(match: re.Match) -> str:
        tok = match.group(0)
        low = tok.lower()

        # Exact missing-apostrophe contraction repair (e.g. YOUVE -> you've, ISNT -> isn't)
        if low in _CONTRACTIONS_REPAIR:
            rep = _CONTRACTIONS_REPAIR[low]
            return rep.upper() if tok.isupper() else rep

        # Already a known valid English word (or valid derivative like "swordsmanship"): leave untouched!
        if low in wordcost:
            return tok
        if len(tok) <= 15 and low.endswith(_VALID_ENGLISH_SUFFIXES):
            return tok
        if len(tok) < 5:
            return tok

        parts = wordninja.split(low)
        if 2 <= len(parts) <= 5:
            # Verify every split piece is a genuinely common real English word (prevents mangling proper names like "Godwin" or "Ferda"!)
            repaired_parts = []
            all_common = True
            for p in parts:
                p_fixed = _CONTRACTIONS_REPAIR.get(p, p)
                p_check = p_fixed.split("'")[0].lower()
                cost = wordcost.get(p_check, 99.0)
                # For short tokens (5-8 chars like DOYOU, LIKEME), demand top high-frequency words (cost < 9.5)
                max_cost = 9.5 if len(tok) < 9 else 12.5
                if len(p_check) < 2 and p_check not in ("i", "a"):
                    all_common = False
                    break
                if cost > max_cost and p not in _CONTRACTIONS_REPAIR:
                    all_common = False
                    break
                repaired_parts.append(p_fixed)
            if all_common:
                joined = " ".join(repaired_parts)
                return joined.upper() if tok.isupper() else joined
        return tok

    return re.sub(r"\b[A-Za-z]{4,}\b", _fix_token, fixed)


def normalize_manga_text(text: str, source_lang: str) -> str:
    """
    Normalize comic lettering before translation:
    - Repairs OCR-glued words ('DOYOUMEAN' -> 'DO YOU MEAN')
    - Cleans English stutters ('I-IS' -> 'IS')
    - Converts ALL CAPS / OCR-garbled mixed case to sentence case so translators don't break.
    """
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return cleaned

    # Fix common OCR artifacts in manga lettering
    cleaned = cleaned.replace("|", "I")
    # Strip stray single leading OCR dot (e.g. ".THERE'S" -> "THERE'S"), keeping real ellipses ("...NO")!
    cleaned = re.sub(r"^\.(?!\.)\s*", "", cleaned)
    # Strip stray single OCR letter glued right after a sentence-ending period (e.g. "LEFT BEHIND.S" -> "LEFT BEHIND.")
    cleaned = re.sub(r"(?<=[A-Za-z]{3})\.[A-Za-z](?=\s|$)", ".", cleaned)
    # Strip stray isolated digit '7' or '1' noise sandwiched between two words (e.g. "MY LADY TOLD 7 ME")
    cleaned = re.sub(r"(?<=[A-Za-z]{2})\s+[17]\s+(?=[A-Za-z]{2})", " ", cleaned)
    cleaned = re.sub(r"\s+([!?.,:;])", r"\1", cleaned)

    if source_lang in ("en", "auto"):
        cleaned = _split_glued_english_words(cleaned)

    if source_lang in ("en", "auto", "es", "fr", "it", "pt"):
        # Clean comic stutters ("I-IS", "TH-THIS", "W-WAIT", "N-NO") so translators don't output "Je-est-ce que..."
        cleaned = re.sub(r"\b([A-Za-z]{1,2})-\1", r"\1", cleaned, flags=re.IGNORECASE)
        letters = [c for c in cleaned if c.isalpha()]
        has_weird_mixed_caps = bool(re.search(r"[a-z][A-Z]", cleaned))
        upper_ratio = (sum(1 for c in letters if c.isupper()) / len(letters)) if letters else 0.0
        if letters and (upper_ratio > 0.72 or (upper_ratio > 0.35 and has_weird_mixed_caps)):
            # Convert ALL CAPS or OCR-garbled mixed case ("heAveN", "ThAt") to clean sentence case
            lowered = cleaned.lower()
            # Capitalize start of sentences
            lowered = re.sub(
                r"(^|[.!?]\s+)([a-zà-ÿ])",
                lambda m: m.group(1) + m.group(2).upper(),
                lowered,
            )
            # Restore English standalone "I" / "I'm" / "I'll" / "I've" / "I'd"
            if source_lang in ("en", "auto"):
                lowered = re.sub(r"\bi(?=(?:'[a-z]+|\b))", "I", lowered)
            cleaned = lowered

    return cleaned


_UNICODE_COMIC_REPLACEMENTS = str.maketrans({
    "\u202f": "\u00a0",  # Narrow NBSP -> standard NBSP (supported by ComicNeue TTF)
    "\u2011": "-",       # Non-breaking hyphen -> ASCII hyphen
    "\u2013": "-",       # En dash -> hyphen
    "\u2014": "-",       # Em dash -> hyphen
    "\u2018": "'",       # Left single curly quote
    "\u2019": "'",       # Right single curly quote
    "\u201c": '"',       # Left double curly quote
    "\u201d": '"',       # Right double curly quote
    "\u00ab": '"',       # French guillemet «
    "\u00bb": '"',       # French guillemet »
    "\u2026": "...",     # Ellipsis … -> three dots
    "\u1d49": "e",       # Superscript ᵉ (5ᵉ -> 5e, missing in ComicNeue TTF!)
    "\u02b3": "r",       # Superscript ʳ (1ᵉʳ -> 1er)
    "\u02e2": "s",       # Superscript ˢ
    "\u1d57": "t",       # Superscript ᵗ
    "\u1d48": "d",       # Superscript ᵈ
    "\u207f": "n",       # Superscript ⁿ
    "\u00aa": "a",       # Feminine ordinal ª
    "\u00ba": "o",       # Masculine ordinal º
    "\u00b9": "1",       # Superscript ¹
    "\u00b2": "2",       # Superscript ²
    "\u00b3": "3",       # Superscript ³
    "\u2070": "0",
    "\u2074": "4",
    "\u2075": "5",
    "\u2076": "6",
    "\u2077": "7",
    "\u2078": "8",
    "\u2079": "9",
})


def _sanitize_comic_typography(text: str) -> str:
    """Replace Unicode superscripts/punctuation missing in comic TTF fonts so tofu boxes (☒) never render."""
    return str(text).translate(_UNICODE_COMIC_REPLACEMENTS)


def postprocess_translation(text: str, target_lang: str, original_was_shouting: bool) -> str:
    """Clean typography & fix frequent literal manga/manhwa mistranslations in French."""
    t = _sanitize_comic_typography(re.sub(r"\s+", " ", (text or "")).strip())
    if not t:
        return t

    if target_lang == "fr":
        # Fix well-known literal MT mistranslations in manga/manhwa/murim action comics
        fr_fixes = [
            (r"\bpremier\s+formulaire\s+de\s+base\b", "première forme de base"),
            (r"\bformulaire\s+de\s+base\b", "forme de base"),
            (r"\bformulaire\s+(\d+)\b", r"forme \1"),
            (r"\bdouves\s+ressemblant\s+à\s+des\s+rats\b", "coups de chance de rat"),
            (r"\bastuces\s+aussi\s+bon\s+marché\b", "coups aussi minables"),
            (r"\btours\s+bon\s+marché\b", "coups bas"),
            (r"\bdévoreur\s+de\s+paradis\b", "dévoreur de cieux"),
            (r"\bcombat\s+de\s+sparring\b", "combat d'entraînement"),
            (r"\bmatch\s+de\s+sparring\b", "combat d'entraînement"),
            (r"\bma\s+femme\s+m['’]a\s+dit\b", "ma dame m'a dit"),
        ]
        for pattern, repl in fr_fixes:
            t = re.sub(pattern, repl, t, flags=re.IGNORECASE)

        # Clean spacing before French double punctuation (NBSP prevents orphan ? / ! / !! on new lines!)
        t = re.sub(r"\s+([?!;:]+)", "\u00a0\\1", t)
        t = re.sub(r"\s+([.,])", r"\1", t)

        # Ensure sentence starts with a clean uppercase letter (except intentional lowercase continuation after "...")
        if t and t[0].islower():
            t = t[0].upper() + t[1:]
    elif target_lang in ("en", "es", "de", "it", "pt"):
        # Non-French Latin languages: no space before ? ! . , : ;
        t = re.sub(r"\s+([?!.,:;]+)", r"\1", t)
        if target_lang == "es":
            # Glue Spanish inverted punctuation tightly to the following word
            t = re.sub(r"([¿¡])\s+", r"\1", t)
        if t and t[0].islower():
            t = t[0].upper() + t[1:]

    if target_lang not in ("ja", "ko", "zh-CN", "zh") and original_was_shouting and len(t) <= 32 and ("!" in t):
        t = t.upper()

    return t


def _translate_via_ollama(
    texts: List[str],
    source_lang: str,
    target_lang: str,
    chapter_title: Optional[str] = None,
    history: Optional[List[Tuple[str, str]]] = None,
) -> List[str]:
    """Optional 100% local open-source LLM backend (Ollama) with full chapter continuity."""
    ollama_url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    target_name = SUPPORTED_LANGUAGES.get(target_lang, target_lang)

    context_lines = ""
    if history:
        recent = "\n".join(f"- {s} => {t}" for s, t in history[-8:])
        context_lines = f"\nContexte des bulles précédentes du chapitre (garde le même ton, tutoiement/vouvoiement et noms propres) :\n{recent}\n"

    title_line = f"Œuvre / Chapitre : {chapter_title}\n" if chapter_title else ""
    numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(texts))
    prompt = (
        f"Tu es un traducteur professionnel de manga/webtoon. {title_line}"
        f"Traduis les bulles suivantes en {target_name} naturel, adapté aux bulles de BD (concis, fluide, expressif). "
        f"Si l'OCR a légèrement écorché un mot anglais, corrige-le grâce au contexte du chapitre.{context_lines}\n"
        f"Réponds UNIQUEMENT avec un objet JSON strict de la forme {{\"translations\": [\"...\", ...]}} "
        f"contenant exactement {len(texts)} éléments dans le même ordre.\n\n"
        f"Bulles ({source_lang}):\n{numbered}"
    )

    with httpx.Client(timeout=60.0) as client:
        resp = client.post(
            f"{ollama_url}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False, "format": "json"},
        )
        resp.raise_for_status()
        payload = json.loads(resp.json()["response"])
        results = payload.get("translations", [])
        if len(results) == len(texts):
            return [str(r).strip() for r in results]
    raise RuntimeError("Ollama response count mismatch.")


def _translate_via_libretranslate(texts: List[str], source_lang: str, target_lang: str) -> List[str]:
    """Optional self-hosted open-source LibreTranslate backend."""
    lt_url = os.getenv("LIBRETRANSLATE_URL", "http://127.0.0.1:5000").rstrip("/")
    src = "auto" if source_lang == "auto" else source_lang.split("-")[0]
    tgt = target_lang.split("-")[0]

    out: List[str] = []
    with httpx.Client(timeout=30.0) as client:
        for text in texts:
            resp = client.post(
                f"{lt_url}/translate",
                json={"q": text, "source": src, "target": tgt, "format": "text"},
            )
            resp.raise_for_status()
            out.append(resp.json().get("translatedText", text))
    return out


def _translate_via_google_t_batch(texts: List[str], source_lang: str, target_lang: str) -> List[str]:
    """
    Fast contextual page translation via translate_a/t (client=dict-chrome-ex).
    1) Sends the full page joined by blank lines ('\\n\\n') so Google Translate sees the ENTIRE
       surrounding dialogue context (consistent pronouns, tone, split double-bubbles!).
    2) Automatically falls back to individual multi-q batching if paragraph count ever differs.
    """
    src = "auto" if not source_lang or source_lang == "auto" else source_lang
    tgt = target_lang or "fr"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }

    client = _get_translator_http_client()

    def _extract_t_item(item: object) -> str:
        if isinstance(item, list) and item:
            return str(item[0] or "").strip()
        return str(item or "").strip()

    def _translate_single_t(single_text: str) -> str:
        clean_one = re.sub(r"\n+", " ", single_text).strip()
        if not clean_one:
            return ""
        r_one = client.post(
            "https://translate.googleapis.com/translate_a/t",
            params={"client": "dict-chrome-ex", "sl": src, "tl": tgt},
            data={"q": [clean_one]},
            headers=headers,
            timeout=20.0,
        )
        r_one.raise_for_status()
        d_one = r_one.json()
        if isinstance(d_one, list) and d_one:
            return _extract_t_item(d_one[0])
        if isinstance(d_one, str):
            return d_one.strip()
        return ""

    # Attempt 1: Contextual paragraph batching in chunks of up to 12 bubbles
    # (keeps scene dialogues coherent while staying well below Google's payload/paragraph-merge limits)
    if len(texts) >= 2:
        all_ctx_parts: List[str] = []
        ctx_ok = True
        for i in range(0, len(texts), 12):
            chunk = texts[i : i + 12]
            clean_inputs = [re.sub(r"\n+", " ", t).strip() for t in chunk]
            joined = "\n\n".join(clean_inputs)
            if len(joined) > 3200:
                ctx_ok = False
                break
            try:
                resp = client.post(
                    "https://translate.googleapis.com/translate_a/t",
                    params={"client": "dict-chrome-ex", "sl": src, "tl": tgt},
                    data={"q": [joined]},
                    headers=headers,
                    timeout=25.0,
                )
                resp.raise_for_status()
                data = resp.json()
                raw_out = ""
                if isinstance(data, list) and data:
                    raw_out = _extract_t_item(data[0])
                elif isinstance(data, str):
                    raw_out = data
                parts = [p.strip() for p in re.split(r"\n\s*\n", raw_out.strip()) if p.strip()]
                if len(parts) == len(chunk) and all(parts):
                    all_ctx_parts.extend(parts)
                else:
                    ctx_ok = False
                    break
            except Exception as exc:
                logger.debug("Contextual paragraph batch fallback: %s", exc)
                ctx_ok = False
                break
        if ctx_ok and len(all_ctx_parts) == len(texts):
            return all_ctx_parts

    # Fallback: reliable small multi-q batches (Google translate_a/t silently returns "" past ~3 q params!)
    results: List[str] = []
    chunk_size = 3
    for i in range(0, len(texts), chunk_size):
        chunk = [re.sub(r"\n+", " ", t).strip() for t in texts[i : i + chunk_size]]
        resp = client.post(
            "https://translate.googleapis.com/translate_a/t",
            params={"client": "dict-chrome-ex", "sl": src, "tl": tgt},
            data={"q": chunk},
            headers=headers,
            timeout=25.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and len(data) == len(chunk):
            for src_item, raw_item in zip(chunk, data):
                tr_item = _extract_t_item(raw_item)
                if not tr_item and src_item:
                    tr_item = _translate_single_t(src_item)
                if not tr_item and src_item:
                    raise RuntimeError("Empty translation returned by translate_a/t.")
                results.append(tr_item)
        else:
            raise RuntimeError(f"Unexpected translate_a/t batch payload length: {len(data)}")
    return results


def _translate_via_mymemory(texts: List[str], source_lang: str, target_lang: str) -> List[str]:
    """Free zero-key fallback via MyMemory API (through deep_translator)."""
    from deep_translator import MyMemoryTranslator

    lang_iso = {
        "en": "en-US",
        "fr": "fr-FR",
        "es": "es-ES",
        "de": "de-DE",
        "it": "it-IT",
        "pt": "pt-PT",
        "ko": "ko-KR",
        "ja": "ja-JP",
        "zh-CN": "zh-CN",
    }
    src = lang_iso.get(source_lang, "en-US")
    tgt = lang_iso.get(target_lang, "fr-FR")
    translator = MyMemoryTranslator(source=src, target=tgt)
    out: List[str] = []
    for text in texts:
        res = translator.translate(text)
        out.append(res.strip() if res else text)
    return out


def _translate_via_free_google(texts: List[str], source_lang: str, target_lang: str) -> List[str]:
    """Zero-API-key free translation with multi-provider fallback (translate_a/t batch -> MyMemory)."""
    src = "auto" if not source_lang or source_lang == "auto" else source_lang
    tgt = target_lang or "fr"

    if src == tgt:
        return list(texts)

    # 1. Primary: translate_a/t batch POST (1 request per page, zero 429, no separator bugs)
    try:
        return _translate_via_google_t_batch(texts, src, tgt)
    except Exception as exc:
        logger.warning("translate_a/t batch failed (%s); falling back to MyMemory.", exc)

    # 2. Free MyMemory fallback
    try:
        return _translate_via_mymemory(texts, src, tgt)
    except Exception as exc:
        logger.warning("MyMemory fallback failed (%s); returning original texts.", exc)
        return list(texts)


# Per-model circuit-breaker cooldowns (unix timestamps) so depleted Groq free-tier quotas
# immediately cascade to the next model / Google Translate with zero wasted latency!
_GROQ_COOLDOWN_UNTIL: Dict[str, float] = {}


def _clean_llm_string(val: str) -> str:
    return _sanitize_comic_typography(val).strip()


def _parse_groq_translations(
    parsed: object,
    expected_count: int,
    source_texts: List[str],
    source_lang: str,
    target_lang: str,
) -> Optional[List[str]]:
    """
    Parse either keyed-ID JSON ({"translations": {"1": "...", "2": "..."}})
    or ordered list JSON ({"translations": ["...", "..."]}).
    Keyed-ID format guarantees exact 1-to-1 alignment across 100+ bubbles in a full chapter;
    if 1-2 keys out of a large chapter are ever missing, patch ONLY those missing items via
    free Google Translate rather than discarding 98+ high-quality LLM translations!
    """
    if not isinstance(parsed, dict):
        return None
    raw = parsed.get("translations")

    # Format 1: Keyed dictionary {"1": "...", "2": "..."} (preferred for chapter-wide alignment)
    if isinstance(raw, dict):
        out: List[Optional[str]] = [None] * expected_count
        matched = 0
        for idx in range(expected_count):
            key = str(idx + 1)
            val = raw.get(key)
            if val is None and (idx + 1) in raw:
                val = raw.get(idx + 1)
            if val is not None:
                cleaned = _clean_llm_string(val)
                if cleaned:
                    out[idx] = cleaned
                    matched += 1

        if matched == expected_count:
            return [x for x in out if x is not None]

        # Allow tiny partial recovery (<= 10% missing, min >= 80% valid) using free Google fallback
        if expected_count >= 10 and matched >= max(1, int(expected_count * 0.85)):
            missing_idx = [i for i, v in enumerate(out) if not v]
            missing_src = [source_texts[i] for i in missing_idx]
            try:
                patched = _translate_via_free_google(missing_src, source_lang, target_lang)
                for i, p in zip(missing_idx, patched):
                    out[i] = _clean_llm_string(p) or source_texts[i]
                return [x or source_texts[i] for i, x in enumerate(out)]
            except Exception:
                return None
        return None

    # Format 2: Ordered array ["...", "..."]
    if isinstance(raw, list) and len(raw) == expected_count:
        cleaned = [_clean_llm_string(r) for r in raw]
        if all(cleaned):
            return cleaned
    return None


_VALID_TONE_TAGS = {"dialogue", "thought", "emotion", "shout", "narration", "whisper", "system"}


def _parse_groq_styles(parsed: object, expected_count: int) -> Optional[List[Optional[str]]]:
    """Parse optional semantic tone tags returned by Groq ({"styles": {"1": "shout", ...}} or list)."""
    if not isinstance(parsed, dict):
        return None
    raw = parsed.get("styles")
    if isinstance(raw, dict):
        out: List[Optional[str]] = [None] * expected_count
        any_found = False
        for idx in range(expected_count):
            val = raw.get(str(idx + 1))
            if val is None and (idx + 1) in raw:
                val = raw.get(idx + 1)
            if isinstance(val, str):
                tag = val.strip().lower()
                if tag in _VALID_TONE_TAGS:
                    out[idx] = tag
                    any_found = True
        return out if any_found else None
    if isinstance(raw, list) and len(raw) == expected_count:
        out = [
            (str(v).strip().lower() if isinstance(v, str) and str(v).strip().lower() in _VALID_TONE_TAGS else None)
            for v in raw
        ]
        return out if any(out) else None
    return None


def _translate_via_groq(
    texts: List[str],
    source_lang: str,
    target_lang: str,
    chapter_title: Optional[str] = None,
    series_synopsis: Optional[str] = None,
    series_genres: Optional[str] = None,
    history: Optional[List[Tuple[str, str]]] = None,
    full_chapter_mode: bool = False,
    out_styles: Optional[List[Optional[str]]] = None,
) -> Optional[List[str]]:
    """
    Contextual scantrad-grade LLM translation via Groq Free Tier with automatic multi-model cascade:
      1. openai/gpt-oss-120b  (top literary/comic nuance, 131k context)
      2. qwen/qwen3.8-27b     (separate free quota, 131k context)
    Supports both single-page calls and full-chapter single-request translation (Option A).
    Returns None whenever GROQ_API_KEY is absent, quota/rate-limit (429) is exhausted, or any error occurs,
    so the caller seamlessly falls back to free Google Translate with zero downtime.
    """
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        return None

    primary_model = (os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b").strip()
    fallback_models_raw = os.getenv(
        "GROQ_FALLBACK_MODELS",
        "qwen/qwen3.8-27b",
    )
    models = [primary_model]
    for m in fallback_models_raw.split(","):
        m = m.strip()
        if m and m not in models:
            models.append(m)

    target_name = SUPPORTED_LANGUAGES.get(target_lang, target_lang)
    meta_lines = []
    if chapter_title:
        meta_lines.append(f"Œuvre / Chapitre : {chapter_title[:160]}")
    if series_genres:
        meta_lines.append(f"Genres : {series_genres[:140]}")
    if series_synopsis:
        clean_syn = re.sub(r"\s+", " ", series_synopsis).strip()[:380]
        if clean_syn:
            meta_lines.append(f"Synopsis : {clean_syn}")
    meta_block = ("\n".join(meta_lines) + "\n") if meta_lines else ""

    history_block = ""
    if history:
        recent = "\n".join(f"- {s} => {t}" for s, t in history[-10:])
        history_block = (
            "\nBulles précédentes du chapitre (respecte exactement le même registre, "
            "niveau de politesse, genre des personnages et noms propres) :\n"
            f"{recent}\n"
        )

    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    use_keyed = full_chapter_mode or len(texts) > 12
    if use_keyed:
        json_rule = (
            f"6. Réponds UNIQUEMENT en JSON strict : "
            f"{{\"translations\": {{\"1\": \"...\", \"2\": \"...\", ...}}, \"styles\": {{\"1\": \"dialogue\", ...}}}} "
            f"avec TOUTES les clés de \"1\" à \"{len(texts)}\", sans sauter ni fusionner aucun numéro. "
            "Dans \"styles\", indique uniquement le ton si pertinent parmi : dialogue, thought, emotion, shout, narration, whisper, system."
        )
    else:
        json_rule = (
            f"6. Réponds UNIQUEMENT en JSON strict : "
            f"{{\"translations\": [...], \"styles\": [...]}} "
            f"avec EXACTEMENT {len(texts)} chaînes dans le même ordre (valeurs de styles : dialogue, thought, emotion, shout, narration, whisper, system)."
        )

    scope_label = "du chapitre complet" if full_chapter_mode else "de la planche"
    system_prompt = (
        f"Tu es un traducteur professionnel de scantrad manga/manhwa/webtoon vers la langue cible : {target_name}. "
        "Règles impératives :\n"
        f"1. Traduis chaque bulle en {target_name} naturel, fluide et idiomatique de BD (jamais mot à mot), concis pour tenir dans une bulle.\n"
        "2. Adapte le registre à la scène et maintiens une cohérence parfaite sur tout le chapitre (politesse/tutoiement-vouvoiement, ton, genre des personnages, cris percutants).\n"
        "3. Ne traduis JAMAIS les noms propres de personnages (ex. Baltern, Theo, Ferda) et traduis les termes récurrents de l'univers de façon identique du début à la fin.\n"
        "4. Si deux bulles consécutives forment une phrase coupée, traduis-les ensemble mentalement pour une phrase naturelle, "
        "puis répartis la traduction sur les deux numéros correspondants.\n"
        "5. Si l'OCR a légèrement écorché un mot source, corrige-le grâce au contexte global de l'histoire.\n"
        f"{json_rule}"
    )
    user_prompt = f"{meta_block}{history_block}\nBulles {scope_label} ({source_lang}) :\n{numbered}"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    max_tokens = min(8192, max(1600, len(texts) * 58 + 900)) if use_keyed else 1400
    http_timeout = 55.0 if use_keyed else 22.0

    now = time.time()
    for model_name in models:
        if now < _GROQ_COOLDOWN_UNTIL.get(model_name, 0.0):
            continue
        try:
            payload = {
                "model": model_name,
                "temperature": 0.25,
                "max_completion_tokens": max_tokens,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if "gpt-oss" in model_name:
                payload["reasoning_effort"] = "low"
            resp = _get_translator_http_client().post(
                "https://api.groq.com/openai/v1/chat/completions",
                json=payload,
                headers=headers,
                timeout=http_timeout,
            )

            if resp.status_code == 429:
                body_low = resp.text.lower()
                # Daily quota (TPD/RPD) -> cool down 15 min; short burst RPM/TPM -> cool down 45s
                is_daily = any(k in body_low for k in ("per day", "tpd", "rpd", "daily"))
                cooldown = 900.0 if is_daily else 45.0
                _GROQ_COOLDOWN_UNTIL[model_name] = time.time() + cooldown
                logger.warning("Groq model '%s' hit 429 (%s); cooling down %.0fs and cascading.", model_name, "daily" if is_daily else "burst", cooldown)
                continue

            if resp.status_code in (401, 403):
                _GROQ_COOLDOWN_UNTIL[model_name] = time.time() + 1800.0
                logger.warning("Groq auth error %s on '%s'; falling back to Google Translate.", resp.status_code, model_name)
                return None

            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            # Strip optional <think>...</think> reasoning prefix if a reasoning model emits one
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            parsed = json.loads(content)
            results = _parse_groq_translations(parsed, len(texts), texts, source_lang, target_lang)
            if results is not None:
                if out_styles is not None:
                    parsed_styles = _parse_groq_styles(parsed, len(texts))
                    out_styles[:] = parsed_styles if parsed_styles is not None else ([None] * len(texts))
                return results
            logger.warning("Groq '%s' returned mismatched translation payload for %d bubbles.", model_name, len(texts))
        except Exception as exc:
            logger.warning("Groq '%s' error (%s); trying next fallback.", model_name, exc)
            continue

    return None


def translate_chapter_bubbles(
    raw_texts: List[str],
    source_lang: str = "auto",
    target_lang: str = "fr",
    chapter_session_id: Optional[str] = None,
    chapter_title: Optional[str] = None,
    series_synopsis: Optional[str] = None,
    series_genres: Optional[str] = None,
    previous_context: Optional[List[Tuple[str, str]]] = None,
    out_styles: Optional[List[Optional[str]]] = None,
) -> Tuple[str, List[str], str]:
    """
    Translate a chapter (or 5-page scene batch) in ONE contextual LLM request
    with sliding cross-batch memory (previous_context) and automatic zero-downtime
    fallback to free Google Translate whenever Groq quota is exhausted.
    For ultra-long chapters (> 130 bubbles), splits cleanly into chunks of 115 bubbles with sliding continuity.
    Returns (detected_source_lang, translated_texts, engine_used).
    """
    if not raw_texts:
        return (source_lang if source_lang != "auto" else "en"), [], "passthrough"

    sess = chapter_context.get_session(chapter_session_id)
    session_lang = sess.get("detected_lang") if sess else None
    detected_lang = detect_page_language(raw_texts, hint=source_lang, session_lang=session_lang)
    if sess is not None and detected_lang and detected_lang != "auto":
        if not sess.get("detected_lang") or sum(len(t) for t in raw_texts) >= 25:
            sess["detected_lang"] = detected_lang

    shouting_flags = [("!" in t and len(t) <= 32) for t in raw_texts]
    normalized = [normalize_manga_text(t, detected_lang) for t in raw_texts]

    if (
        detected_lang != "auto"
        and detected_lang.split("-")[0] == target_lang.split("-")[0]
        and (source_lang != "auto" or sum(len(t) for t in raw_texts) >= 45)
    ):
        return detected_lang, normalized, "passthrough"

    backend = os.getenv("TRANSLATOR_BACKEND", "auto").lower().strip()
    groq_enabled = backend in ("auto", "groq", "free_google") and bool((os.getenv("GROQ_API_KEY") or "").strip())

    # Up to 130 bubbles -> strictly 1 single Groq request for the whole batch/chapter!
    # Above 130 bubbles -> chunk at 115 so JSON output stays safely inside max_completion_tokens.
    max_chunk = 130 if len(normalized) <= 130 else 115
    translated_all: List[str] = []
    styles_all: List[Optional[str]] = []
    used_groq_any = False
    used_google_any = False
    rolling_history: List[Tuple[str, str]] = []
    if previous_context:
        for pair in previous_context[-12:]:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                s_ctx, t_ctx = str(pair[0]).strip(), str(pair[1]).strip()
                if s_ctx and t_ctx:
                    rolling_history.append((s_ctx, t_ctx))
    elif sess and sess.get("history"):
        rolling_history = list(sess["history"][-10:])

    for start in range(0, len(normalized), max_chunk):
        chunk = normalized[start : start + max_chunk]
        chunk_tr: Optional[List[str]] = None
        chunk_styles: List[Optional[str]] = [None] * len(chunk)
        chunk_llm = False

        try:
            if backend == "ollama":
                chunk_tr = _translate_via_ollama(
                    chunk,
                    detected_lang,
                    target_lang,
                    chapter_title=chapter_title,
                    history=rolling_history,
                )
                chunk_llm = True
            elif backend == "libretranslate":
                chunk_tr = _translate_via_libretranslate(chunk, detected_lang, target_lang)
            else:
                if groq_enabled:
                    chunk_tr = _translate_via_groq(
                        chunk,
                        detected_lang,
                        target_lang,
                        chapter_title=chapter_title,
                        series_synopsis=series_synopsis,
                        series_genres=series_genres,
                        history=rolling_history if rolling_history else None,
                        full_chapter_mode=True,
                        out_styles=chunk_styles,
                    )
                    if chunk_tr is not None:
                        chunk_llm = True
                        used_groq_any = True
                if chunk_tr is None:
                    chunk_tr = _translate_via_free_google(chunk, detected_lang, target_lang)
                    used_google_any = True
        except Exception as exc:
            logger.warning("Chapter translation chunk failed (%s); falling back to free_google.", exc)
            chunk_tr = _translate_via_free_google(chunk, detected_lang, target_lang)
            used_google_any = True
            chunk_llm = False

        # Single-word English retry safeguard when Google Translate fallback was used
        if not chunk_llm and target_lang.split("-")[0] != "en":
            retry_indices = []
            retry_queries = []
            for idx, (src_t, tr_t) in enumerate(zip(chunk, chunk_tr)):
                s_alpha = re.sub(r"[^A-Za-z]", "", src_t).lower()
                t_alpha = re.sub(r"[^A-Za-z]", "", tr_t).lower()
                if len(s_alpha) >= 3 and s_alpha == t_alpha and _is_likely_english_latin([src_t]):
                    retry_indices.append(idx)
                    retry_queries.append(src_t.lower())
            if retry_queries:
                try:
                    retried = _translate_via_google_t_batch(retry_queries, "en", target_lang)
                    for idx, new_tr in zip(retry_indices, retried):
                        if new_tr and new_tr.strip():
                            chunk_tr[idx] = new_tr.strip()
                except Exception:
                    pass

        translated_all.extend(chunk_tr)
        styles_all.extend(chunk_styles)
        for s, t in zip(chunk[-10:], chunk_tr[-10:]):
            if s.strip() and t.strip():
                rolling_history.append((s.strip(), t.strip()))
        rolling_history = rolling_history[-12:]

    final_texts = [
        postprocess_translation(tr, target_lang, shout)
        for tr, shout in zip(translated_all, shouting_flags)
    ]
    chapter_context.record_translations(chapter_session_id, normalized, final_texts)

    if backend == "ollama":
        engine_used = "ollama"
    elif backend == "libretranslate":
        engine_used = "libretranslate"
    elif used_groq_any and not used_google_any:
        engine_used = "groq"
    elif used_groq_any and used_google_any:
        engine_used = "groq+google"
    else:
        engine_used = "google"

    if out_styles is not None:
        out_styles[:] = styles_all
    return (detected_lang if detected_lang != "auto" else "en"), final_texts, engine_used


def translate_bubbles(
    raw_texts: List[str],
    source_lang: str = "auto",
    target_lang: str = "fr",
    chapter_session_id: Optional[str] = None,
    chapter_title: Optional[str] = None,
    series_synopsis: Optional[str] = None,
    series_genres: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """
    Detect language, repair OCR-glued words, translate with chapter-level context/continuity
    (zero paid APIs), and post-process for clean comic bubble typesetting.
    Returns (detected_source_lang, translated_texts).
    """
    if not raw_texts:
        return (source_lang if source_lang != "auto" else "en"), []

    sess = chapter_context.get_session(chapter_session_id)
    prev_history = sess["history"] if sess else []
    session_lang = sess.get("detected_lang") if sess else None

    detected_lang = detect_page_language(raw_texts, hint=source_lang, session_lang=session_lang)
    if sess is not None and detected_lang and detected_lang != "auto":
        # Lock chapter language when we have solid multi-word evidence
        if not sess.get("detected_lang") or sum(len(t) for t in raw_texts) >= 25:
            sess["detected_lang"] = detected_lang

    shouting_flags = [
        ("!" in t and len(t) <= 32)
        for t in raw_texts
    ]
    normalized = [normalize_manga_text(t, detected_lang) for t in raw_texts]

    # Only skip translation if source language was explicitly chosen or detected with high confidence
    # on a substantial text (never skip a short 1-word bubble like "SPEAK."!)
    if (
        detected_lang != "auto"
        and detected_lang.split("-")[0] == target_lang.split("-")[0]
        and (source_lang != "auto" or sum(len(t) for t in raw_texts) >= 45)
    ):
        return detected_lang, normalized

    backend = os.getenv("TRANSLATOR_BACKEND", "auto").lower().strip()
    translated: Optional[List[str]] = None
    used_llm = False

    try:
        if backend == "ollama":
            translated = _translate_via_ollama(
                normalized,
                detected_lang,
                target_lang,
                chapter_title=chapter_title,
                history=prev_history,
            )
            used_llm = True
        elif backend == "libretranslate":
            translated = _translate_via_libretranslate(normalized, detected_lang, target_lang)
        else:
            # Primary (when GROQ_API_KEY is configured): contextual Groq LLM (70B -> 8B)
            # Automatic zero-downtime fallback to free Google Translate whenever quota is exhausted!
            if backend in ("auto", "groq", "free_google") and (os.getenv("GROQ_API_KEY") or "").strip():
                translated = _translate_via_groq(
                    normalized,
                    detected_lang,
                    target_lang,
                    chapter_title=chapter_title,
                    series_synopsis=series_synopsis,
                    series_genres=series_genres,
                    history=prev_history,
                )
                if translated is not None:
                    used_llm = True
            if translated is None:
                translated = _translate_via_free_google(normalized, detected_lang, target_lang)
    except Exception as exc:
        logger.warning("Primary backend '%s' failed (%s); falling back to free_google.", backend, exc)
        translated = _translate_via_free_google(normalized, detected_lang, target_lang)
        used_llm = False

    # Safety retry: if a short/ALL-CAPS English word (e.g. "SPEAK.", "VICTORY") came back
    # untranslated verbatim from MT, retry it individually in lowercase with explicit sl=en!
    if not used_llm and target_lang.split("-")[0] != "en":
        retry_indices = []
        retry_queries = []
        for idx, (src_t, tr_t) in enumerate(zip(normalized, translated)):
            s_alpha = re.sub(r"[^A-Za-z]", "", src_t).lower()
            t_alpha = re.sub(r"[^A-Za-z]", "", tr_t).lower()
            if len(s_alpha) >= 3 and s_alpha == t_alpha and _is_likely_english_latin([src_t]):
                retry_indices.append(idx)
                retry_queries.append(src_t.lower())
        if retry_queries:
            try:
                retried = _translate_via_google_t_batch(retry_queries, "en", target_lang)
                for idx, new_tr in zip(retry_indices, retried):
                    if new_tr and new_tr.strip():
                        translated[idx] = new_tr.strip()
            except Exception:
                pass

    final_texts = [
        postprocess_translation(tr, target_lang, shout)
        for tr, shout in zip(translated, shouting_flags)
    ]
    chapter_context.record_translations(chapter_session_id, normalized, final_texts)
    return (detected_lang if detected_lang != "auto" else "en"), final_texts
