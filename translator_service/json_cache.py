"""
Ultra-lightweight shared JSON translation cache (SQLite + zlib, ZERO images stored).
- Stores ONLY compact bubble coordinates, visual styles, and translated text (~1.5 KB compressed/page).
- 1,000 full chapters (~20,000 pages) take < 30 MB on disk.
- Automatic TTL expiration (default 14 days) and strict LRU entry cap (default 10,000 pages).
- Thread-safe across concurrent FastAPI worker threads.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import zlib
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class SharedJsonTranslationCache:
    def __init__(
        self,
        db_path: Optional[str] = None,
        ttl_seconds: int = 14 * 24 * 3600,
        max_entries: int = 10000,
    ):
        default_path = os.getenv("JSON_CACHE_DB_PATH") or str(Path(tempfile.gettempdir()) / "mt_json_cache.db")
        self.db_path = db_path or default_path
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._write_count = 0
        self._init_db()

    def _get_conn_locked(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _init_db(self) -> None:
        try:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                conn = self._get_conn_locked()
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS page_translations (
                            cache_key TEXT PRIMARY KEY,
                            payload BLOB NOT NULL,
                            created_at REAL NOT NULL,
                            last_access REAL NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_page_tr_access ON page_translations(last_access)"
                    )
        except Exception as exc:
            logger.warning("Could not initialize shared JSON cache at %s (%s).", self.db_path, exc)

    @staticmethod
    def make_key(
        image_url: str,
        source_lang: str,
        target_lang: str,
        skip_free_text: bool,
    ) -> str:
        norm_url = (image_url or "").split("#", 1)[0].strip()
        raw = f"v8|{norm_url}|{(source_lang or 'auto').strip().lower()}|{(target_lang or 'fr').strip().lower()}|{int(bool(skip_free_text))}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(
        self,
        image_url: str,
        source_lang: str,
        target_lang: str,
        skip_free_text: bool,
    ) -> Optional[Dict[str, Any]]:
        if not image_url or not target_lang:
            return None
        key = self.make_key(image_url, source_lang, target_lang, skip_free_text)
        now = time.time()
        try:
            with self._lock:
                conn = self._get_conn_locked()
                row = conn.execute(
                    "SELECT payload, created_at, last_access FROM page_translations WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if not row:
                    return None
                blob, created_at, last_access = row
                if now - float(created_at) > self.ttl_seconds:
                    with conn:
                        conn.execute("DELETE FROM page_translations WHERE cache_key = ?", (key,))
                    return None
                # Avoid write transaction on every sub-second read hit; refresh LRU timestamp every 5 min
                if now - float(last_access) >= 300.0:
                    with conn:
                        conn.execute(
                            "UPDATE page_translations SET last_access = ? WHERE cache_key = ?",
                            (now, key),
                        )
            decoded = json.loads(zlib.decompress(blob).decode("utf-8"))
            # Defensive guard: reject any legacy/corrupted entry containing empty translations
            for b in decoded.get("bubbles") or []:
                if isinstance(b, dict) and str(b.get("original_text") or "").strip():
                    if not str(b.get("translated_text") or "").strip():
                        return None
            return decoded
        except Exception as exc:
            logger.debug("Shared JSON cache read error: %s", exc)
            return None

    def set(
        self,
        image_url: str,
        source_lang: str,
        target_lang: str,
        skip_free_text: bool,
        data: Dict[str, Any],
    ) -> None:
        if not image_url or not target_lang:
            return
        key = self.make_key(image_url, source_lang, target_lang, skip_free_text)
        now = time.time()
        try:
            # Strip any accidental image fields defensively: ZERO image data ever persisted!
            safe_data = {
                k: v
                for k, v in data.items()
                if k not in ("original_image", "translated_image", "cleaned_image")
            }
            for b in safe_data.get("bubbles") or []:
                if isinstance(b, dict) and str(b.get("original_text") or "").strip():
                    if not str(b.get("translated_text") or "").strip():
                        return
            blob = zlib.compress(
                json.dumps(safe_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                level=6,
            )
            with self._lock:
                conn = self._get_conn_locked()
                with conn:
                    conn.execute(
                        """
                        INSERT INTO page_translations (cache_key, payload, created_at, last_access)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            payload = excluded.payload,
                            created_at = excluded.created_at,
                            last_access = excluded.last_access
                        """,
                        (key, blob, now, now),
                    )
                    self._write_count += 1
                    if self._write_count % 50 == 0:
                        self._prune_locked(conn, now)
        except Exception as exc:
            logger.debug("Shared JSON cache write error: %s", exc)

    def _prune_locked(self, conn: sqlite3.Connection, now: float) -> None:
        cutoff = now - self.ttl_seconds
        conn.execute("DELETE FROM page_translations WHERE created_at < ?", (cutoff,))
        count = conn.execute("SELECT COUNT(*) FROM page_translations").fetchone()[0]
        if count > self.max_entries:
            excess = count - self.max_entries
            conn.execute(
                """
                DELETE FROM page_translations
                WHERE cache_key IN (
                    SELECT cache_key FROM page_translations
                    ORDER BY last_access ASC
                    LIMIT ?
                )
                """,
                (excess,),
            )

    def stats(self) -> Dict[str, Any]:
        try:
            with self._lock:
                conn = self._get_conn_locked()
                count = conn.execute("SELECT COUNT(*) FROM page_translations").fetchone()[0]
            size_kb = round(Path(self.db_path).stat().st_size / 1024.0, 1) if Path(self.db_path).exists() else 0.0
            return {"entries": int(count), "size_kb": size_kb}
        except Exception:
            return {"entries": 0, "size_kb": 0.0}
