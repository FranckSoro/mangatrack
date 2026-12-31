"""Offline unit tests for MangaTrack scan source connectors (AniVerse FR & Asura Scans EN)."""
from __future__ import annotations

import asyncio
import html as html_lib
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import httpx

from translator_service.auth import build_worker_auth_token
from translator_service.extractor import ExtractionError, extract_chapter_from_url
from translator_service.main import app
from translator_service.sources import (
    AniverseSource,
    AsuraScansSource,
    find_source_for_url,
    get_source,
    is_allowed_proxy_image_url,
    list_sources,
)
from translator_service.sources.asurascans import strip_asura_hash
from translator_service.sources.base import (
    DomainRateLimiter,
    EphemeralMetadataCache,
    normalize_chapter_number,
    parse_iso_datetime,
)


def _wrap_rsc(payload_str: str) -> str:
    return f"<html><head><title>Blue Lock - Chapitre 372 | Aniverse</title></head><body><script>self.__next_f.push([1,{json.dumps(payload_str)}])</script></body></html>"


def _encode_astro(obj):
    if isinstance(obj, list):
        return [1, [_encode_astro(item) for item in obj]]
    if isinstance(obj, dict):
        return [0, {k: _encode_astro(v) for k, v in obj.items()}]
    return [0, obj]


def _wrap_astro_island(component_name: str, props_dict: dict, extra_html: str = "") -> str:
    # Astro root props object maps top-level keys directly to [tag, value]
    encoded_root = {k: _encode_astro(v) for k, v in props_dict.items()}
    escaped = html_lib.escape(json.dumps(encoded_root), quote=True)
    return (
        f"<html><head><title>Test - Asura Scans</title></head><body>"
        f"{extra_html}"
        f'<astro-island component-url="/_astro/{component_name}.js" props="{escaped}"></astro-island>'
        f"</body></html>"
    )


class SourceHelpersTests(unittest.TestCase):
    def test_chapter_number_and_iso_datetime_normalization(self):
        self.assertEqual(normalize_chapter_number(12), "12")
        self.assertEqual(normalize_chapter_number("12.50"), "12.5")
        self.assertEqual(normalize_chapter_number("Chapter 207.0"), "207")
        self.assertIsNone(normalize_chapter_number(""))
        self.assertIsNone(normalize_chapter_number(True))

        self.assertEqual(parse_iso_datetime("2026-12-30T15:16:42.290265Z"), "2026-12-30T15:16:42.290265Z")
        self.assertIsNone(parse_iso_datetime("0001-01-01T00:00:00Z"))
        self.assertIsNone(parse_iso_datetime("not-a-date"))

        self.assertEqual(strip_asura_hash("solo-leveling-ragnarok-c987e2a8"), "solo-leveling-ragnarok")
        self.assertEqual(strip_asura_hash("solo-leveling-ragnarok"), "solo-leveling-ragnarok")

    def test_registry_and_proxy_allowlist(self):
        keys = [s.key for s in list_sources()]
        self.assertEqual(keys, ["aniverse", "asurascans"])
        self.assertIsInstance(get_source("aniverse"), AniverseSource)
        self.assertIsInstance(get_source("asurascans"), AsuraScansSource)
        self.assertEqual(find_source_for_url("https://aniverse.fr/read/blue-lock/abc").key, "aniverse")
        self.assertEqual(find_source_for_url("https://asurascans.com/comics/foo-a1b2c3d4/chapter/5").key, "asurascans")

        self.assertTrue(is_allowed_proxy_image_url("https://cdn.onefy.me/raw/manga/x/001.png"))
        self.assertTrue(is_allowed_proxy_image_url("https://cdn.asurascans.com/asura-images/chapters/x/1.webp"))
        self.assertFalse(is_allowed_proxy_image_url("https://evil.example/secret.png"))
        self.assertFalse(is_allowed_proxy_image_url("http://127.0.0.1:8000/internal.png"))


class AniverseConnectorTests(unittest.TestCase):
    def setUp(self):
        self.source = AniverseSource(
            rate_limiter=DomainRateLimiter(0.0),
            cache=EphemeralMetadataCache(max_items=32),
        )

    def test_parse_latest_series_and_chapter_rsc(self):
        latest_payload = json.dumps(
            [
                {
                    "id": "1487a4d2-9e2c-4b8e-bcda-2d9c62814860",
                    "slug": "blue-lock",
                    "title": "Blue Lock",
                    "titleEnglish": "Blue Lock",
                    "titleNative": "ブルーロック",
                    "alId": 106130,
                    "malId": 114745,
                    "image": "https://cdn.onefy.me/t/manga/1487/poster.jpg",
                    "type": "Manga",
                    "status": "Ongoing",
                    "latestChapters": [
                        {
                            "id": "ch-372-uuid",
                            "number": "372",
                            "updatedAt": "2026-12-26T08:44:58.428Z",
                            "premiumUntil": None,
                        },
                        {
                            "id": "ch-371-uuid",
                            "number": "371.5",
                            "updatedAt": "2026-12-19T08:00:00.000Z",
                            "premiumUntil": None,
                        },
                    ],
                }
            ]
        )
        items = self.source.parse_latest_html(_wrap_rsc(f"5:{latest_payload}\n"))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].slug, "blue-lock")
        self.assertEqual(items[0].anilist_id, 106130)
        self.assertEqual([c.chapter_number for c in items[0].latest_chapters], ["372", "371.5"])
        self.assertEqual(items[0].latest_chapters[0].chapter_url, "https://aniverse.fr/read/blue-lock/ch-372-uuid")

        # Series detail RSC
        meta_json = json.dumps(
            {
                "slug": "blue-lock",
                "title": "Blue Lock",
                "alId": 106130,
                "authors": ["Muneyuki Kaneshiro"],
                "genres": ["Action", "Sports"],
                "description": "Un programme <br> intensif.",
                "image": "https://cdn.onefy.me/t/manga/1487/poster.jpg",
            }
        )
        chapters_json = json.dumps(
            [
                {
                    "id": "ch-1-uuid",
                    "number": "1",
                    "title": "Vol.1 Ch.1",
                    "updatedAt": "2026-09-30T21:58:35.556Z",
                    "previewImage": "https://cdn.onefy.me/t/manga/1487/chapter-thumbs/first-page-1.jpg",
                },
                {
                    "id": "ch-372-uuid",
                    "number": "372",
                    "title": "Intelligence",
                    "updatedAt": "2026-12-26T08:44:58.428Z",
                    "previewImage": "https://cdn.onefy.me/t/manga/1487/chapter-thumbs/first-page-372.jpg",
                },
            ]
        )
        detail = self.source.parse_series_html(
            _wrap_rsc(f"1:{meta_json}\n2:{chapters_json}\n"),
            series_url="https://aniverse.fr/manga/blue-lock",
        )
        self.assertEqual(detail.title, "Blue Lock")
        self.assertEqual(detail.anilist_id, 106130)
        self.assertEqual(detail.author, "Muneyuki Kaneshiro")
        self.assertEqual([c.chapter_number for c in detail.chapters], ["372", "1"])

        # Chapter pages RSC
        pages_json = json.dumps(
            [
                {"id": "p1", "width": 1115, "height": 1600, "src": "https://cdn.onefy.me/raw/manga/1487/c372/001.png"},
                {"id": "p2", "width": 1115, "height": 1600, "src": "https://cdn.onefy.me/raw/manga/1487/c372/002.jpg"},
            ]
        )
        chapter = self.source.parse_chapter_html(
            _wrap_rsc(f"9:{pages_json}\n"),
            chapter_url="https://aniverse.fr/read/blue-lock/ch-372-uuid",
        )
        self.assertEqual(chapter.chapter_number, 372)
        self.assertEqual(chapter.series_page_url, "https://aniverse.fr/manga/blue-lock")
        self.assertEqual(
            [p.url for p in chapter.pages],
            [
                "https://cdn.onefy.me/raw/manga/1487/c372/001.png",
                "https://cdn.onefy.me/raw/manga/1487/c372/002.jpg",
            ],
        )

    def test_known_anilist_lookup_and_search(self):
        known_resp = httpx.Response(
            200,
            json={"items": [{"alId": 106130, "id": "blue-lock", "title": "Blue Lock"}]},
            request=httpx.Request("GET", "https://aniverse.fr/api/manga/known?alIds=106130"),
        )
        with patch.object(self.source, "_http_get", return_value=known_resp):
            mapping = self.source.resolve_known_anilist_ids([106130])
        self.assertEqual(mapping[106130]["slug"], "blue-lock")
        self.assertEqual(mapping[106130]["series_url"], "https://aniverse.fr/manga/blue-lock")

    def test_handles_dict_title_and_html_entities(self):
        meta_json = json.dumps(
            {
                "slug": "omniscient-readers-viewpoint",
                "title": {
                    "english": "Omniscient Reader's Viewpoint",
                    "romaji": "Jeonjijeok Dokja Sijeom",
                    "native": "전지적 독자 시점",
                    "userPreferred": "Omniscient Reader's Viewpoint",
                },
                "alId": 119257,
                "authors": ["singNsong"],
            }
        )
        detail = self.source.parse_series_html(
            _wrap_rsc(f"1:{meta_json}\n"),
            series_url="https://aniverse.fr/manga/omniscient-readers-viewpoint",
        )
        self.assertEqual(detail.title, "Omniscient Reader's Viewpoint")
        self.assertIn("Jeonjijeok Dokja Sijeom", detail.alt_titles)

        pages_json = json.dumps(
            [{"id": "p1", "width": 1000, "height": 1500, "src": "https://cdn.onefy.me/raw/manga/abc/c320/001.webp"}]
        )
        raw_html = (
            "<html><head><title>Omniscient Reader&#x27;s Viewpoint Chapitre 320 Scan VF | Aniverse</title></head>"
            f"<body><script>self.__next_f.push([1,{json.dumps(f'9:{pages_json}')}])</script></body></html>"
        )
        ch = self.source.parse_chapter_html(
            raw_html,
            chapter_url="https://aniverse.fr/read/omniscient-readers-viewpoint/ch-320-uuid",
        )
        self.assertEqual(ch.title, "Omniscient Reader's Viewpoint Chapitre 320 Scan VF")
        self.assertEqual(ch.chapter_number, 320)


class AsuraScansConnectorTests(unittest.TestCase):
    def setUp(self):
        self.source = AsuraScansSource(
            rate_limiter=DomainRateLimiter(0.0),
            cache=EphemeralMetadataCache(max_items=32),
        )

    def test_parse_latest_search_series_and_chapter_islands(self):
        latest_html = _wrap_astro_island(
            "LatestUpdates.CRRsDgTr",
            {
                "chapters": [
                    {
                        "id": 101,
                        "number": 79,
                        "published_at": "2026-12-30T15:16:42Z",
                        "comic_name": "Solo Leveling: Ragnarok",
                        "comic_slug": "solo-leveling-ragnarok",
                        "comic_public_url": "/comics/solo-leveling-ragnarok-c987e2a8",
                        "comic_cover": "https://cdn.asurascans.com/covers/slr.webp",
                    },
                    {
                        "id": 100,
                        "number": 78.5,
                        "published_at": "2026-12-23T14:00:00Z",
                        "comic_name": "Solo Leveling: Ragnarok",
                        "comic_slug": "solo-leveling-ragnarok",
                        "comic_public_url": "/comics/solo-leveling-ragnarok-c987e2a8",
                        "comic_cover": "https://cdn.asurascans.com/covers/slr.webp",
                    },
                ],
                "mode": "comics",
            },
        )
        latest = self.source.parse_latest_html(latest_html)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0].base_slug, "solo-leveling-ragnarok")
        self.assertEqual(latest[0].series_url, "https://asurascans.com/comics/solo-leveling-ragnarok-c987e2a8")
        self.assertEqual([c.chapter_number for c in latest[0].latest_chapters], ["79", "78.5"])

        # Series chapter list + 404 hash auto-healing
        series_html = _wrap_astro_island(
            "ChapterListReact.CeY0Cmp4",
            {
                "seriesSlug": "solo-leveling-ragnarok",
                "publicUrl": "/comics/solo-leveling-ragnarok-new99999",
                "coverUrl": "https://cdn.asurascans.com/covers/slr.webp",
                "chapters": [
                    {"id": 101, "number": 79, "published_at": "2026-12-30T15:16:42Z", "is_premium": False},
                    {"id": 99, "number": 78, "published_at": "2026-12-23T14:00:00Z", "is_premium": False},
                    {"id": 1, "number": 0, "slug": "chapter-0-49121", "published_at": "2025-01-31T00:00:00Z", "is_premium": False},
                ],
            },
            extra_html="<h1>Solo Leveling: Ragnarok</h1><a href='/genres/action'>Action</a>",
        )
        resp_404 = httpx.Response(404, text="Not Found", request=httpx.Request("GET", "https://asurascans.com/comics/solo-leveling-ragnarok-old11111"))
        resp_search = httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": 2064,
                        "slug": "solo-leveling-ragnarok",
                        "title": "Solo Leveling: Ragnarok",
                        "public_url": "/comics/solo-leveling-ragnarok-new99999",
                        "cover": "https://cdn.asurascans.com/covers/slr.webp",
                    }
                ]
            },
            request=httpx.Request("GET", "https://asurascans.com/api/search?q=solo+leveling+ragnarok"),
        )
        resp_healed = httpx.Response(
            200,
            text=series_html,
            request=httpx.Request("GET", "https://asurascans.com/comics/solo-leveling-ragnarok-new99999"),
        )
        with patch.object(self.source, "_http_get", side_effect=[resp_404, resp_search, resp_healed]):
            detail = self.source.get_series_chapters("https://asurascans.com/comics/solo-leveling-ragnarok-old11111")
        self.assertEqual(detail.series_url, "https://asurascans.com/comics/solo-leveling-ragnarok-new99999")
        self.assertEqual([c.chapter_number for c in detail.chapters], ["79", "78", "0"])
        self.assertEqual(detail.genres, ["Action"])

        # ChapterReader pages + prev/next
        chapter_html = _wrap_astro_island(
            "ChapterReader.Cwvn0HUs",
            {
                "seriesSlug": "solo-leveling-ragnarok-new99999",
                "seriesName": "Solo Leveling: Ragnarok",
                "chapterNumber": 79,
                "isLocked": False,
                "pages": [
                    {"url": "https://cdn.asurascans.com/asura-images/chapters/slr/79/01.webp", "width": 900, "height": 4000},
                    {"url": "https://cdn.asurascans.com/asura-images/chapters/slr/79/02.webp", "width": 900, "height": 4000},
                ],
                "prevChapter": {"number": 78, "slug": "chapter-78"},
                "nextChapter": None,
            },
        )
        ch = self.source.parse_chapter_html(
            chapter_html,
            chapter_url="https://asurascans.com/comics/solo-leveling-ragnarok-new99999/chapter/79",
        )
        self.assertEqual(ch.chapter_number, 79)
        self.assertEqual(len(ch.pages), 2)
        self.assertEqual(ch.prev_chapter_url, "https://asurascans.com/comics/solo-leveling-ragnarok-new99999/chapter/78")
        self.assertIsNone(ch.next_chapter_url)

        # Locked chapter raises clean ExtractionError
        locked_html = _wrap_astro_island(
            "ChapterReader.Cwvn0HUs",
            {"seriesSlug": "slr-new99999", "seriesName": "SLR", "chapterNumber": 80, "isLocked": True, "pages": []},
        )
        with self.assertRaises(ExtractionError):
            self.source.parse_chapter_html(locked_html, chapter_url="https://asurascans.com/comics/slr-new99999/chapter/80")


class SourcesApiRoutesTests(unittest.TestCase):
    def test_sources_endpoints_and_proxy_security(self):
        secret = "test-sources-hmac-secret"
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        async def _exercise():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testworker") as client:
                # 1. Unauthenticated must fail with 401
                unauth = await client.get("/api/sources")
                self.assertEqual(unauth.status_code, 401)

                token = build_worker_auth_token(secret, subject="u7")
                headers = {"X-Translator-Token": token}

                # 2. Authenticated /api/sources lists AniVerse & Asura Scans
                listed = await client.get("/api/sources", headers=headers)
                self.assertEqual(listed.status_code, 200)
                keys = [s["key"] for s in listed.json()["sources"]]
                self.assertEqual(keys, ["aniverse", "asurascans"])

                # 3. Unknown source returns 404
                missing = await client.get("/api/sources/unknown/latest", headers=headers)
                self.assertEqual(missing.status_code, 404)

                # 4. Proxy-image rejects non-allowlisted domain with 403
                bad_proxy = await client.get(
                    "/api/sources/proxy-image",
                    params={"url": "https://evil.example/image.png"},
                    headers=headers,
                )
                self.assertEqual(bad_proxy.status_code, 403)

                # 5. Proxy-image serves allowlisted CDN bytes with detected MIME
                with patch("translator_service.main.validate_public_url", side_effect=lambda u: u), patch(
                    "translator_service.main._fetch_image_cached", return_value=png_bytes
                ):
                    ok_proxy = await client.get(
                        "/api/sources/proxy-image",
                        params={"url": "https://cdn.onefy.me/raw/manga/123/001.png", "referer": "https://aniverse.fr/"},
                        headers=headers,
                    )
                    self.assertEqual(ok_proxy.status_code, 200)
                    self.assertEqual(ok_proxy.headers["content-type"], "image/png")
                    self.assertEqual(ok_proxy.content, png_bytes)

        with patch.dict(os.environ, {"TRANSLATOR_API_SECRET": secret}, clear=False):
            asyncio.run(_exercise())

    @patch("translator_service.extractor.resolve_public_ips", return_value=["93.184.216.34"])
    def test_extract_chapter_from_url_delegates_to_dedicated_connector(self, _mock_dns):
        fake_ch = MagicMock()
        with patch.object(AniverseSource, "get_chapter_pages", return_value=fake_ch) as mock_get:
            res = extract_chapter_from_url("https://aniverse.fr/read/blue-lock/ch-372-uuid")
        self.assertIs(res, fake_ch)
        mock_get.assert_called_once_with("https://aniverse.fr/read/blue-lock/ch-372-uuid")


if __name__ == "__main__":
    unittest.main()
