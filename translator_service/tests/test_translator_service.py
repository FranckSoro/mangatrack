from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import cv2
import httpx
import numpy as np

from translator_service.auth import (
    build_worker_auth_token,
    get_cors_allowed_origins,
    verify_worker_auth_token,
)
from translator_service.extractor import (
    ExtractionError,
    _SafePublicNetworkBackend,
    _detect_series_breadcrumb_and_url,
    _safe_get,
    derive_parent_series_url,
    extract_series_metadata_from_url,
    is_antibot_blocked_response,
    validate_public_url,
)
from translator_service.filters import filter_bubbles_for_quality
from translator_service.font_manager import FONTS_DIR, _pick_font_path, _sanitize_text_for_font
from translator_service.json_cache import SharedJsonTranslationCache
from translator_service.main import (
    _deserialize_scan_bubble,
    _serialize_bubble_for_client,
    _serialize_scan_bubble,
    app,
)
from translator_service.style_and_inpaint import (
    OCRLine,
    TextBubble,
    clean_bubbles_inpaint,
    decode_image_bytes,
    encode_image_data_uri,
    group_lines_into_bubbles,
)
from translator_service.typesetter import render_translated_bubbles_onto_image


class SSRFAndRedirectSecurityTests(unittest.TestCase):
    def test_blocks_loopback_private_metadata_cgnat_and_ipv6_mapped(self):
        forbidden_urls = [
            "http://localhost:8000/admin",
            "http://sub.localhost/test",
            "http://printer.local/ chapter",
            "http://127.0.0.1:8001/health",
            "http://10.0.0.5/secret",
            "http://192.168.1.10/page.jpg",
            "http://172.16.5.4/page.jpg",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.10/internal",
            "http://[::1]:8000/",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:127.0.0.1]/",
            "ftp://example.com/page.jpg",
            "file:///etc/passwd",
        ]
        for bad_url in forbidden_urls:
            with self.subTest(url=bad_url):
                with self.assertRaises(ExtractionError):
                    validate_public_url(bad_url)

    @patch("translator_service.extractor.socket.getaddrinfo")
    def test_allows_valid_public_url_and_blocks_private_dns_resolution(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("93.184.216.34", 443)),
        ]
        self.assertEqual(
            validate_public_url("https://example.com/manga/chapter-1"),
            "https://example.com/manga/chapter-1",
        )

        # Dual-record domain where one A record points to internal/metadata IP must be rejected
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("169.254.169.254", 443)),
        ]
        with self.assertRaises(ExtractionError):
            validate_public_url("https://evil-rebind.example/chapter-1")

    @patch("translator_service.extractor.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))])
    def test_safe_get_blocks_redirect_to_internal_metadata_ip(self, _mock_dns):
        fake_client = MagicMock()
        redirect_resp = httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/iam/"},
            request=httpx.Request("GET", "https://public-manga.example/ch-1"),
        )
        fake_client.get.return_value = redirect_resp

        with self.assertRaises(ExtractionError):
            _safe_get(fake_client, "https://public-manga.example/ch-1")
        # Ensure only the first hop was fetched and the internal redirect target was never called
        self.assertEqual(fake_client.get.call_count, 1)

    @patch("translator_service.extractor.resolve_public_ips", return_value=["93.184.216.34"])
    def test_safe_get_follows_valid_public_redirect(self, _mock_resolve):
        fake_client = MagicMock()
        hop1 = httpx.Response(
            301,
            headers={"Location": "/chapters/chapter-01"},
            request=httpx.Request("GET", "https://public-manga.example/ch-1"),
        )
        hop2 = httpx.Response(
            200,
            text="<html><body>ok</body></html>",
            request=httpx.Request("GET", "https://public-manga.example/chapters/chapter-01"),
        )
        fake_client.get.side_effect = [hop1, hop2]

        resp = _safe_get(fake_client, "https://public-manga.example/ch-1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(fake_client.get.call_count, 2)

    @patch("httpcore.SyncBackend.connect_tcp")
    @patch("translator_service.extractor.resolve_public_ips", return_value=["93.184.216.34"])
    def test_network_backend_connects_directly_to_validated_ip(self, mock_resolve, mock_super_connect):
        backend = _SafePublicNetworkBackend()
        backend.connect_tcp("public-manga.example", 443, timeout=5.0)
        mock_resolve.assert_called_once_with("public-manga.example", 443)
        # Connects to the resolved IP literal ("93.184.216.34"), preventing DNS rebinding TOCTOU
        self.assertEqual(mock_super_connect.call_args[0][0], "93.184.216.34")
        self.assertEqual(mock_super_connect.call_args[0][1], 443)

    @patch("translator_service.extractor._safe_get")
    @patch("translator_service.extractor._create_safe_http_client")
    @patch("translator_service.extractor.resolve_public_ips", return_value=["93.184.216.34"])
    def test_breadcrumb_hint_and_parent_series_metadata_extractor(self, _mock_dns, mock_client_fn, mock_safe_get):
        from bs4 import BeautifulSoup

        self.assertEqual(
            derive_parent_series_url("https://asurascans.com/comics/my-slain-dragon-bride-6e0e08db/chapter/29"),
            "https://asurascans.com/comics/my-slain-dragon-bride-6e0e08db",
        )

        ch_html = """
        <html><body>
          <nav aria-label="breadcrumb">
            <a href="/">Home</a>
            <a href="/comics/my-slain-dragon-bride-6e0e08db">My Slain Dragon Bride</a>
          </nav>
        </body></html>
        """
        hint, parent_url = _detect_series_breadcrumb_and_url(
            BeautifulSoup(ch_html, "html.parser"),
            "https://asurascans.com/comics/my-slain-dragon-bride-6e0e08db/chapter/29",
        )
        self.assertEqual(hint, "My Slain Dragon Bride")
        self.assertEqual(parent_url, "https://asurascans.com/comics/my-slain-dragon-bride-6e0e08db")

        series_html = """
        <html><head>
          <meta property="og:title" content="My Slain Dragon Bride - Asura Scans" />
          <meta property="og:image" content="https://cdn.example/posters/dragon-bride.webp" />
          <meta property="og:description" content="A young knight slays an ancient dragon, only for her to awaken as his bride." />
        </head><body>
          <h1>My Slain Dragon Bride</h1>
          <div><span>Author</span><span>Kim Dragon</span></div>
          <div><span>Alternative</span><span>내가 죽인 용이 아내가 되었다, The Dragon I Slayed Became My Bride</span></div>
          <a href="/genres/fantasy">Fantasy</a>
          <a href="/genres/romance">Romance</a>
        </body></html>
        """
        mock_client_fn.return_value.__enter__.return_value = MagicMock()
        mock_safe_get.return_value = httpx.Response(
            200,
            text=series_html,
            request=httpx.Request("GET", "https://asurascans.com/comics/my-slain-dragon-bride-6e0e08db"),
        )
        meta = extract_series_metadata_from_url("https://asurascans.com/comics/my-slain-dragon-bride-6e0e08db")
        self.assertEqual(meta["title"], "My Slain Dragon Bride")
        self.assertEqual(meta["cover_url"], "https://cdn.example/posters/dragon-bride.webp")
        self.assertEqual(meta["author"], "Kim Dragon")
        self.assertIn("Fantasy", meta["genres"])
        self.assertEqual(len(meta["alt_titles"]), 2)

    def test_antibot_detection_ignores_passive_cloudflare_jsd_beacon(self):
        passive_200_html = (
            "<html><head><title>Mangas | Aniverse</title></head><body>"
            "<script>var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=abc';</script>"
            "</body></html>"
        )
        self.assertFalse(is_antibot_blocked_response(200, passive_200_html))
        self.assertTrue(is_antibot_blocked_response(403, "<html>Forbidden</html>"))
        self.assertTrue(is_antibot_blocked_response(503, "<html>Service Unavailable</html>"))
        self.assertTrue(
            is_antibot_blocked_response(
                200,
                "<html><head><title>Just a moment...</title></head><body>/cdn-cgi/challenge-platform/h/b/</body></html>",
            )
        )


class WorkerAuthAndCorsTests(unittest.TestCase):
    def test_hmac_token_roundtrip_expiry_and_tampering(self):
        secret = "test-shared-secret-key-2026"
        now = 1_800_000_000.0
        token = build_worker_auth_token(secret, subject="u42", ttl_seconds=600, now=now)
        self.assertNotIn(secret, token)
        self.assertEqual(len(token.split(".")), 3)

        self.assertTrue(verify_worker_auth_token(token, secret=secret, now=now + 120))
        # Expired token must fail
        self.assertFalse(verify_worker_auth_token(token, secret=secret, now=now + 601))
        # Tampered subject or signature must fail
        tampered = token.replace(".u42.", ".u99.")
        self.assertFalse(verify_worker_auth_token(tampered, secret=secret, now=now + 10))
        # Wrong secret must fail
        self.assertFalse(verify_worker_auth_token(token, secret="wrong-secret", now=now + 10))
        # Direct shared secret accepted for server-to-server CLI
        self.assertTrue(verify_worker_auth_token(secret, secret=secret, now=now))

    def test_cors_defaults_never_wildcard(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CORS_ALLOWED_ORIGINS", None)
            origins = get_cors_allowed_origins()
            self.assertNotIn("*", origins)
            self.assertIn("https://mangatrackk.vercel.app", origins)

    def test_fastapi_middleware_enforces_token_on_api_routes(self):
        secret = "prod-hmac-secret-xyz"

        async def _exercise():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testworker") as client:
                # /health stays public for probes
                h = await client.get("/health")
                self.assertEqual(h.status_code, 200)
                self.assertTrue(h.json()["auth_enabled"])

                # /api/* without token -> 401
                unauth = await client.post(
                    "/api/translate-chapter",
                    json={"texts": ["Hello"], "source_lang": "en", "target_lang": "fr"},
                )
                self.assertEqual(unauth.status_code, 401)

                # /api/* with valid HMAC token -> 200
                valid_token = build_worker_auth_token(secret, subject="u1", ttl_seconds=300)
                with patch(
                    "translator_service.main.translate_chapter_bubbles",
                    return_value=("en", ["Bonjour"], "mock"),
                ):
                    ok = await client.post(
                        "/api/translate-chapter",
                        headers={"X-Translator-Token": valid_token},
                        json={"texts": ["Hello"], "source_lang": "en", "target_lang": "fr"},
                    )
                self.assertEqual(ok.status_code, 200)
                self.assertEqual(ok.json()["translations"], ["Bonjour"])

        with patch.dict(os.environ, {"TRANSLATOR_API_SECRET": secret}):
            asyncio.run(_exercise())


class ImagePipelineAndCacheTests(unittest.TestCase):
    def _make_synthetic_bubble_page(self) -> tuple[np.ndarray, OCRLine]:
        """Create a 320x320 dark gray comic panel with a white black-bordered speech bubble and black text."""
        img = np.full((320, 320, 3), 55, dtype=np.uint8)
        # Draw white oval bubble with black outline
        cv2.ellipse(img, (160, 160), (95, 65), 0, 0, 360, (255, 255, 255), thickness=-1)
        cv2.ellipse(img, (160, 160), (95, 65), 0, 0, 360, (15, 15, 18), thickness=4)
        # Draw simulated original dark text stroke inside the bubble
        cv2.rectangle(img, (115, 148), (205, 172), (18, 18, 22), thickness=-1)
        line = OCRLine(
            text="SPEAK!",
            confidence=0.98,
            polygon=[[112.0, 146.0], [208.0, 146.0], [208.0, 174.0], [112.0, 174.0]],
            x=112,
            y=146,
            w=96,
            h=28,
        )
        return img, line

    def test_group_filter_clean_typeset_and_serialize_roundtrip(self):
        img, line = self._make_synthetic_bubble_page()
        bubbles = group_lines_into_bubbles(img, [line], comic_regions=None)
        self.assertEqual(len(bubbles), 1)

        kept, skipped = filter_bubbles_for_quality(bubbles, img_w=320, img_h=320, source_lang_hint="en")
        self.assertIsNone(skipped)
        self.assertEqual(len(kept), 1)

        b = kept[0]
        b.parent_bubble_box = (60, 90, 260, 230)
        b.translated_text = "Où es-tu ?!"

        # Clean original black bar inside the white bubble
        cleaned = clean_bubbles_inpaint(img, [b])
        self.assertEqual(cleaned.shape, img.shape)
        # Center of text area should now be bright white (>= 240) while outer panel stays dark (55)
        self.assertGreater(float(np.mean(cleaned[155:165, 150:170])), 240.0)
        self.assertEqual(int(cleaned[10, 10, 0]), 55)

        # Typeset translated French text onto cleaned bubble
        rendered = render_translated_bubbles_onto_image(cleaned, [b], target_lang="fr")
        self.assertEqual(rendered.shape, img.shape)
        # Rendered bubble interior now has dark ink pixels where translated glyphs were drawn
        self.assertLess(float(np.min(rendered[115:205, 85:235])), 80.0)

        # Scan serialization + client serialization round-trip
        scan_dict = _serialize_scan_bubble(b)
        restored = _deserialize_scan_bubble(scan_dict)
        self.assertEqual(restored.translated_text, "Où es-tu ?!")
        self.assertEqual(len(restored.lines), 1)

        client_dict = _serialize_bubble_for_client(restored, 320, 320)
        self.assertIn("bubble_shape", client_dict)
        self.assertIn("tone", client_dict)
        self.assertEqual(client_dict["translated_text"], "Où es-tu ?!")

        # WebP data URI codec round-trip
        uri = encode_image_data_uri(rendered, quality=85)
        self.assertTrue(uri.startswith("data:image/webp;base64,"))
        import base64
        raw_webp = base64.b64decode(uri.split(",", 1)[1])
        decoded_rgb, resized = decode_image_bytes(raw_webp)
        self.assertFalse(resized)
        self.assertEqual(decoded_rgb.shape, (320, 320, 3))

    def test_french_punctuation_gluing_and_superscript_sanitization(self):
        b = TextBubble(id=1, x=0, y=0, w=120, h=60, original_text="5ᵉ étage ?!")
        font_path = _pick_font_path(b, target_lang="fr")
        self.assertTrue(font_path.exists() or FONTS_DIR.exists())
        sanitized = _sanitize_text_for_font('5ᵉ étage ?!', font_path, target_lang="fr")
        # Superscript 'ᵉ' normalized to 'e' (zero tofu box) and NBSP glued before '?!'
        self.assertIn("5e", sanitized)
        self.assertIn("étage\u00a0?!", sanitized)

    def test_shared_json_cache_compresses_metadata_without_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cache.sqlite3")
            cache = SharedJsonTranslationCache(db_path=db_path, ttl_seconds=3600, max_entries=100)
            payload = {
                "width": 800,
                "height": 2400,
                "detected_lang": "en",
                "bubbles_count": 1,
                "bubbles": [{"id": 0, "original_text": "Hello", "translated_text": "Salut"}],
                "original_image": "data:image/webp;base64,SHOULD_BE_STRIPPED",
                "translated_image": "data:image/webp;base64,SHOULD_BE_STRIPPED",
            }
            cache.set("https://cdn.example/ch1/01.webp#top", "auto", "fr", False, payload)
            hit = cache.get("https://cdn.example/ch1/01.webp#other", "auto", "fr", False)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["bubbles"][0]["translated_text"], "Salut")
            self.assertNotIn("original_image", hit)
            self.assertNotIn("translated_image", hit)
            self.assertEqual(cache.stats()["entries"], 1)
            cache.close()

    def test_opencv_decode_resize_and_decoded_cache_readonly(self):
        from translator_service.main import EphemeralDecodedImageCache

        big = np.full((600, 1400, 3), 210, dtype=np.uint8)
        cv2.rectangle(big, (100, 100), (500, 400), (20, 30, 180), thickness=-1)
        ok, enc = cv2.imencode(".webp", big, [cv2.IMWRITE_WEBP_QUALITY, 85])
        self.assertTrue(ok)
        decoded, was_resized = decode_image_bytes(enc.tobytes(), max_width=1120)
        self.assertTrue(was_resized)
        self.assertEqual(decoded.shape[1], 1120)

        dcache = EphemeralDecodedImageCache(max_bytes=16 * 1024 * 1024, ttl_seconds=60)
        dcache.set("https://cdn.example/p1.webp", decoded, was_resized)
        cached_hit = dcache.get("https://cdn.example/p1.webp")
        self.assertIsNotNone(cached_hit)
        self.assertFalse(cached_hit[0].flags.writeable)

        # Eviction regression test: inserting multiple images exceeding max_bytes must evict cleanly without ValueError
        evict_cache = EphemeralDecodedImageCache(max_bytes=decoded.nbytes * 2, ttl_seconds=60)
        for idx in range(5):
            evict_cache.set(f"https://cdn.example/evict_{idx}.webp", decoded.copy(), was_resized)
        self.assertIsNotNone(evict_cache.get("https://cdn.example/evict_4.webp"))
        self.assertIsNone(evict_cache.get("https://cdn.example/evict_0.webp"))

    def test_shared_json_cache_rejects_empty_translations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cache_empty.sqlite3")
            cache = SharedJsonTranslationCache(db_path=db_path, ttl_seconds=3600, max_entries=100)
            poisoned = {
                "width": 900,
                "height": 2000,
                "detected_lang": "en",
                "bubbles_count": 1,
                "bubbles": [{"id": 1, "original_text": "WHOA! THE WATER...!", "translated_text": ""}],
            }
            cache.set("https://cdn.example/ch105/07.webp", "en", "fr", False, poisoned)
            self.assertIsNone(cache.get("https://cdn.example/ch105/07.webp", "en", "fr", False))
            cache.close()

    def test_radiant_golden_bubble_classified_as_emotion_and_uses_distinct_fonts(self):
        from translator_service.style_and_inpaint import _classify_bubble_shape

        # Create a golden starburst bubble with white core + saturated warm gold outer rays
        roi = np.full((300, 300, 3), (255, 252, 245), dtype=np.uint8)
        pts = []
        for k in range(36):
            ang = (k / 36.0) * 2.0 * np.pi
            r = 128 if (k % 2 == 0) else 88
            pts.append([int(150 + r * np.cos(ang)), int(150 + r * np.sin(ang))])
        cv2.fillPoly(roi, [np.array(pts, dtype=np.int32)], (215, 185, 110))
        core_mask = np.zeros((300, 300), dtype=np.uint8)
        cv2.circle(core_mask, (150, 150), 76, 255, thickness=-1)
        # Add slight spiky indentations to core_mask so solidity < 0.91
        for k in range(18):
            ang = (k / 18.0) * 2.0 * np.pi
            px, py = int(150 + 76 * np.cos(ang)), int(150 + 76 * np.sin(ang))
            cv2.circle(core_mask, (px, py), 14, 0, thickness=-1)
        roi[core_mask > 0] = (255, 255, 255)

        shape = _classify_bubble_shape(core_mask, "bubble", roi_orig=roi)
        self.assertEqual(shape, "radiant")

        # Verify distinct font roles across bubble types
        f_dialog = _pick_font_path(TextBubble(id=1, x=0, y=0, w=200, h=100, original_text="Hello", tone="dialogue"), "fr")
        f_emotion = _pick_font_path(TextBubble(id=2, x=0, y=0, w=200, h=100, original_text="Amazing!", bubble_shape="radiant", tone="emotion"), "fr")
        f_thought = _pick_font_path(TextBubble(id=3, x=0, y=0, w=200, h=100, original_text="Hmm...", bubble_shape="cloud", tone="thought"), "fr")
        f_narr = _pick_font_path(TextBubble(id=4, x=0, y=0, w=200, h=100, original_text="Later...", bubble_shape="rect", tone="narration"), "fr")
        f_shout = _pick_font_path(TextBubble(id=5, x=0, y=0, w=200, h=100, original_text="STOP!!", bubble_shape="spiky", tone="shout", is_shouting=True), "fr")
        f_whisper = _pick_font_path(TextBubble(id=6, x=0, y=0, w=200, h=100, original_text="psst", tone="whisper"), "fr")

        self.assertEqual(f_dialog.name, "ComicNeue-Bold.ttf")
        self.assertEqual(f_emotion.name, "BalsamiqSans-BoldItalic.ttf")
        self.assertEqual(f_thought.name, "ComicNeue-BoldItalic.ttf")
        self.assertEqual(f_narr.name, "BarlowSemiCondensed-Bold.ttf")
        self.assertEqual(f_shout.name, "BarlowSemiCondensed-ExtraBold.ttf")
        self.assertEqual(f_whisper.name, "PatrickHand-Regular.ttf")

    def test_nms_prunes_nested_subboxes_and_duplicate_text_free(self):
        from translator_service.bubble_detector import ComicRegion, _nms_regions

        regions = [
            ComicRegion("text_bubble", 124, 107, 347, 185, 0.88),
            ComicRegion("text_bubble", 195, 244, 283, 278, 0.54),
            ComicRegion("text_bubble", 122, 106, 347, 284, 0.52),
            ComicRegion("text_bubble", 135, 437, 679, 516, 0.90),
            ComicRegion("text_free", 135, 437, 679, 516, 0.30),
        ]
        pruned = _nms_regions(regions)
        self.assertEqual(len(pruned), 2)
        self.assertTrue(all(r.kind == "text_bubble" for r in pruned))

    def test_story_page_with_watermark_is_never_dropped_as_credit_page(self):
        # 1. Tall webtoon strip (900x16000) with dialogue bubbles + 1 Asura watermark
        strip_bubbles = [
            TextBubble(id=1, x=100, y=500, w=200, h=80, original_text="YOU TOLD ME I SHOULD BE HAPPY, DIDN'T YOU?", bubble_kind="bubble"),
            TextBubble(id=2, x=100, y=1500, w=200, h=80, original_text="I THINK I'LL BE EVEN HAPPIER WITH THIS.", bubble_kind="bubble"),
            TextBubble(id=3, x=100, y=2500, w=200, h=80, original_text="I READ ON THE SCROLL THAT IT WORKS.", bubble_kind="bubble"),
            TextBubble(id=4, x=50, y=15800, w=180, h=30, original_text="ASURASCANSCOM", bubble_kind="free_text"),
        ]
        kept, reason = filter_bubbles_for_quality(strip_bubbles, img_w=900, img_h=16000, source_lang_hint="en")
        self.assertIsNone(reason)
        # Only the ASURASCANSCOM watermark is dropped; all 3 dialogue bubbles (including "READ ON THE SCROLL") are kept!
        self.assertEqual(len(kept), 3)
        self.assertFalse(any("ASURASCANS" in b.original_text for b in kept))

        # 2. Normal-height manga page (800x1200) with 3 speech bubbles + corner watermark -> still translated!
        manga_bubbles = [
            TextBubble(id=1, x=100, y=100, w=180, h=70, original_text="WAIT FOR ME!", bubble_kind="bubble"),
            TextBubble(id=2, x=400, y=300, w=180, h=70, original_text="WE HAVE NO TIME.", bubble_kind="bubble"),
            TextBubble(id=3, x=200, y=600, w=180, h=70, original_text="LET'S GO NOW.", bubble_kind="bubble"),
            TextBubble(id=4, x=20, y=1150, w=160, h=25, original_text="READ AT ASURASCANS.COM", bubble_kind="free_text"),
        ]
        kept_m, reason_m = filter_bubbles_for_quality(manga_bubbles, img_w=800, img_h=1200, source_lang_hint="en")
        self.assertIsNone(reason_m)
        self.assertEqual(len(kept_m), 3)

        # 3. Genuine short scanlation credit banner (1120x748) -> still skipped cleanly as credit_page!
        banner_bubbles = [
            TextBubble(id=1, x=100, y=100, w=400, h=60, original_text="ASURASCANS.COM", bubble_kind="free_text"),
            TextBubble(id=2, x=100, y=220, w=400, h=60, original_text="JOIN OUR DISCORD FOR UPDATES", bubble_kind="free_text"),
            TextBubble(id=3, x=100, y=320, w=300, h=50, original_text="TL: ALEX  PR: SAM  TS: KAI", bubble_kind="free_text"),
        ]
        kept_b, reason_b = filter_bubbles_for_quality(banner_bubbles, img_w=1120, img_h=748, source_lang_hint="en")
        self.assertEqual(reason_b, "credit_page")
        self.assertEqual(len(kept_b), 0)


if __name__ == "__main__":
    unittest.main()
