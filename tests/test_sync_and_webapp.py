"""Tests for SyncManager incremental Marked-for-Later sync, permanent retention, WIP updates, FTS5, and WSGI routes."""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode
from xml.etree import ElementTree as ET

from ao3_archive.app import create_app, encode_ao3_tag
from ao3_archive.db import ArchiveDB, WorkFilter
from ao3_archive.parser import MarkedWorkStub, parse_work_html
from ao3_archive.sync import SyncManager
from config import Config
from tests.test_parser import (
    SAMPLE_MULTI_CHAPTER_WORK_HTML,
    SAMPLE_SINGLE_CHAPTER_WORK_HTML,
)


class FakeAO3Client:
    """Deterministic fake AO3 client simulating Marked for Later changes and WIP chapter updates."""

    def __init__(self) -> None:
        self.to_read_stubs: list[MarkedWorkStub] = []
        self.works_payloads: dict[int, dict[str, Any]] = {}
        self.nav_index_overrides: dict[int, tuple[int, str]] = {}
        self.fail_work_ids: set[int] = set()
        self.fetched_work_ids: list[int] = []
        self.checked_index_ids: list[int] = []

    def fetch_marked_for_later(self) -> tuple[list[MarkedWorkStub], int]:
        return list(self.to_read_stubs), 0

    def check_work_chapter_index(self, work_id: int) -> tuple[int, str]:
        self.checked_index_ids.append(work_id)
        if work_id in self.nav_index_overrides:
            return self.nav_index_overrides[work_id]
        if work_id not in self.works_payloads:
            raise LookupError(f"Work {work_id} 404")
        w = self.works_payloads[work_id]
        return int(w["chapters_count"]), str(w.get("updated_at") or "")

    def fetch_work(self, work_id: int) -> dict[str, Any]:
        self.fetched_work_ids.append(work_id)
        if work_id in self.fail_work_ids:
            raise RuntimeError(f"Simulated transient failure on {work_id}")
        if work_id not in self.works_payloads:
            raise LookupError(f"Work {work_id} 404")
        return self.works_payloads[work_id]


def call_wsgi(
    app: Any,
    method: str,
    path: str,
    *,
    query: str = "",
    form: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    body_bytes = urlencode(form).encode("utf-8") if form else b""
    decoded_path = unquote(path)
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": decoded_path.encode("utf-8").decode("latin-1"),
        "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(body_bytes)),
        "CONTENT_TYPE": "application/x-www-form-urlencoded" if form else "",
        "wsgi.input": io.BytesIO(body_bytes),
    }
    if cookies:
        environ["HTTP_COOKIE"] = "; ".join(f"{k}={v}" for k, v in cookies.items())

    captured: dict[str, Any] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = {k: v for k, v in headers}

    chunks = app(environ, start_response)
    return captured["status"], captured["headers"], b"".join(chunks)


class EndToEndArchiveTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp_dir.name)
        self.cfg = Config.from_env(data_dir=self.data_dir)
        self.cfg.ao3_username = "mini_lxc_reader"
        self.cfg.ao3_password = "secret_password"
        self.cfg.sync_on_startup = False

        self.db = ArchiveDB(self.cfg.db_path)
        self.fake_client = FakeAO3Client()
        self.sync_mgr = SyncManager(
            self.cfg,
            self.db,
            client_factory=lambda _cfg, _db: self.fake_client,  # type: ignore[return-value]
        )
        self.app = create_app(self.cfg, self.db, self.sync_mgr)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_sync_permanent_retention_and_wip_updates(self) -> None:
        w1001 = parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001)
        w1002 = parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 1002)
        self.fake_client.works_payloads = {1001: w1001, 1002: w1002}
        self.fake_client.to_read_stubs = [
            MarkedWorkStub(
                work_id=1001,
                title=w1001["title"],
                updated_date="2026-12-12",
                chapters_count=2,
                chapters_expected=4,
                words=14250,
            ),
            MarkedWorkStub(
                work_id=1002,
                title=w1002["title"],
                updated_date="2026-11-01",
                chapters_count=1,
                chapters_expected=1,
                words=3800,
            ),
        ]

        # Run 1: both works downloaded when max_downloads=0 (batch mode)
        res1 = self.sync_mgr.run_sync(trigger_source="test", max_downloads=0)
        self.assertEqual(res1["status"], "completed")
        self.assertEqual(res1["downloaded_new"], 2)
        self.assertEqual(self.fake_client.fetched_work_ids, [1001, 1002])

        # Run 2: nothing changed -> zero redundant work HTTP fetches!
        self.fake_client.fetched_work_ids.clear()
        res2 = self.sync_mgr.run_sync(trigger_source="test")
        self.assertEqual(res2["downloaded_new"], 0)
        self.assertEqual(res2["updated_existing"], 0)
        self.assertEqual(self.fake_client.fetched_work_ids, [])

        # Run 3: User removes Work 1002 AND Work 1001 from AO3 Marked for Later!
        # Meanwhile Work 1001 (a WIP) posts Chapter 3 on AO3!
        w1001_v2 = dict(w1001)
        w1001_v2["chapters"] = list(w1001["chapters"]) + [
            {
                "chapter_number": 3,
                "ao3_chapter_id": 90003,
                "title": "Dawn on the Bridge",
                "published_at": "2026-12-14",
                "summary_html": "",
                "start_notes_html": "",
                "end_notes_html": "",
                "content_html": "<p>Sunrise gilded the brass railings.</p>",
                "words": 2100,
            }
        ]
        w1001_v2["chapters_count"] = 3
        w1001_v2["words"] = 16350
        w1001_v2["updated_at"] = "2026-12-14"
        self.fake_client.works_payloads[1001] = w1001_v2
        self.fake_client.to_read_stubs = []  # Both removed from AO3 Marked for Later!

        res3 = self.sync_mgr.run_sync(trigger_source="test", check_wips=True, max_downloads=0)
        self.assertEqual(res3["status"], "completed")
        self.assertEqual(res3["wips_checked"], 1)
        self.assertEqual(res3["updated_existing"], 1)

        # Run 4: WIP unchanged -> lightweight /navigate index check avoids full fetch_work!
        self.fake_client.fetched_work_ids.clear()
        self.fake_client.checked_index_ids.clear()
        res4 = self.sync_mgr.run_sync(trigger_source="test", check_wips=True, max_downloads=1)
        self.assertEqual(res4["status"], "completed")
        self.assertEqual(self.fake_client.checked_index_ids, [1001])
        self.assertEqual(self.fake_client.fetched_work_ids, [])

        # Verify BOTH works remain permanently in the local archive!
        all_works = self.db.search_works(WorkFilter())
        self.assertEqual(all_works["total"], 2)

        updated_1001 = self.db.get_work(1001)
        assert updated_1001 is not None
        self.assertEqual(updated_1001["chapters_count"], 3)
        self.assertEqual(updated_1001["on_ao3_to_read"], 0)
        self.assertEqual(len(updated_1001["chapters"]), 3)

        # FTS5 full-text search finds prose from newly synced Chapter 3!
        fts_hits = self.db.search_works(WorkFilter(query="Phosphorescent"))
        self.assertEqual(fts_hits["total"], 1)
        self.assertEqual(fts_hits["works"][0]["work_id"], 1001)

        fts_ch3 = self.db.search_works(WorkFilter(query="gilded railings"))
        self.assertEqual(fts_ch3["total"], 1)

        # Include & Exclude tag filters + Word Count filter
        inc_res = self.db.search_works(
            WorkFilter(include_tags={"relationship": ["Caitlyn/Vi (League of Legends)"]})
        )
        self.assertEqual(inc_res["total"], 1)

        exc_res = self.db.search_works(
            WorkFilter(exclude_tags={"rating": ["Mature"]})
        )
        self.assertEqual(exc_res["total"], 1)
        self.assertEqual(exc_res["works"][0]["work_id"], 1002)

        wc_res = self.db.search_works(WorkFilter(words_from=10000))
        self.assertEqual(wc_res["total"], 1)
        self.assertEqual(wc_res["works"][0]["work_id"], 1001)

    def test_web_routes_reader_bookmarks_skins_and_epub_export(self) -> None:
        self.db.upsert_work(parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001))
        self.db.upsert_work(parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 1002))

        # Home page
        status, _, body = call_wsgi(self.app, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Starlight Over Piltover", body)
        self.assertIn(b"Coffee at Midnight", body)

        # Fandoms directory
        status, _, body = call_wsgi(self.app, "GET", "/media")
        self.assertEqual(status, 200)
        self.assertIn(b"Arcane: League of Legends", body)

        # Tag route with AO3 *s* slash encoding ("Caitlyn/Vi (League of Legends)")
        encoded_rel = encode_ao3_tag("Caitlyn/Vi (League of Legends)")
        status, _, body = call_wsgi(self.app, "GET", f"/tags/{encoded_rel}/works")
        self.assertEqual(status, 200)
        self.assertIn(b"1 - 1 of 1 Works in Caitlyn/Vi (League of Legends)", body)

        # Series route
        status, _, body = call_wsgi(self.app, "GET", "/series/555")
        self.assertEqual(status, 200)
        self.assertIn(b"Undercity Chronicles", body)

        # Chapter-by-chapter reader & reading progress tracking
        status, _, body = call_wsgi(self.app, "GET", "/works/1001/chapters/2")
        self.assertEqual(status, 200)
        self.assertIn(b"Neon Fog", body)
        self.assertNotIn(b"The Clockwork Tower</h2>", body)

        # Revisiting Chapter 1 shows "Resume Chapter 2" prompt!
        status, _, body = call_wsgi(self.app, "GET", "/works/1001")
        self.assertEqual(status, 200)
        self.assertIn(b"Resume Chapter 2", body)
        self.assertIn(b"#workskin .chat-bubble", body)

        # Entire Work mode renders all chapters together
        status, _, body = call_wsgi(
            self.app, "GET", "/works/1001", query="view_full_work=true"
        )
        self.assertEqual(status, 200)
        self.assertIn(b"The Clockwork Tower", body)
        self.assertIn(b"Neon Fog", body)

        # Bookmark creation & Recs page
        status, _, _ = call_wsgi(
            self.app,
            "POST",
            "/works/1001/bookmark",
            form={
                "notes": "Absolute favorite Arcane slow burn!",
                "bookmarker_tags": "Favorites, Comfort Read",
                "is_rec": "1",
            },
        )
        self.assertEqual(status, 303)

        status, _, body = call_wsgi(
            self.app, "GET", "/bookmarks", query="recs_only=true"
        )
        self.assertEqual(status, 200)
        self.assertIn(b"Absolute favorite Arcane slow burn!", body)
        self.assertIn(b"Comfort Read", body)

        # Reversi dark mode skin cookie
        status, headers, _ = call_wsgi(
            self.app, "GET", "/skin", query="skin=reversi&next=/works"
        )
        self.assertEqual(status, 303)
        self.assertIn("ao3_skin=reversi", headers.get("Set-Cookie", ""))

        status, _, body = call_wsgi(
            self.app, "GET", "/works", cookies={"ao3_skin": "reversi"}
        )
        self.assertEqual(status, 200)
        self.assertIn(b"/static/css/skin-reversi.css", body)

        # Offline Standalone HTML Download
        status, headers, html_dl = call_wsgi(
            self.app, "GET", "/downloads/1001/Starlight_Over_Piltover.html"
        )
        self.assertEqual(status, 200)
        self.assertIn("attachment;", headers.get("Content-Disposition", ""))
        self.assertIn(b"The Clockwork Tower", html_dl)
        self.assertIn(b"Neon Fog", html_dl)

        # Offline EPUB 3 Download (validate OCF structure & XML validity!)
        status, headers, epub_dl = call_wsgi(
            self.app, "GET", "/downloads/1001/Starlight_Over_Piltover.epub"
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/epub+zip")
        with zipfile.ZipFile(io.BytesIO(epub_dl), "r") as zf:
            names = zf.namelist()
            self.assertEqual(names[0], "mimetype")
            self.assertEqual(zf.read("mimetype"), b"application/epub+zip")
            self.assertEqual(zf.getinfo("mimetype").compress_type, zipfile.ZIP_STORED)
            # Parse XML files strictly to guarantee e-reader compatibility
            for xml_entry in (
                "META-INF/container.xml",
                "OEBPS/content.opf",
                "OEBPS/nav.xhtml",
                "OEBPS/toc.ncx",
                "OEBPS/preface.xhtml",
                "OEBPS/chapter_001.xhtml",
                "OEBPS/chapter_002.xhtml",
            ):
                self.assertIn(xml_entry, names)
                ET.fromstring(zf.read(xml_entry))


        # Static stylesheets, Readings, Chapter Index, Kudos, Mark-as-Read, Search, & Sync JSON API
        for static_path in (
            "/static/css/ao3.css",
            "/static/css/skin-reversi.css",
            "/static/css/skin-snow_blue.css",
            "/static/css/skin-low_vision.css",
        ):
            st, hdrs, css_body = call_wsgi(self.app, "GET", static_path)
            self.assertEqual(st, 200, static_path)
            self.assertIn("text/css", hdrs.get("Content-Type", ""))
            self.assertGreater(len(css_body), 50)

        st, _, nav_body = call_wsgi(self.app, "GET", "/works/1001/navigate")
        self.assertEqual(st, 200)
        self.assertIn(b"1. The Clockwork Tower", nav_body)
        self.assertIn(b"2. Neon Fog", nav_body)

        st, _, _ = call_wsgi(self.app, "POST", "/works/1001/kudos")
        self.assertEqual(st, 303)

        st, _, _ = call_wsgi(
            self.app, "POST", "/works/1001/mark", form={"mark_action": "read", "next": "/readings?show=to-read"}
        )
        self.assertEqual(st, 303)

        # Work 1001 marked as read locally -> local to-read has 1 left (1002), while /works still has both 2!
        st, _, to_read_body = call_wsgi(self.app, "GET", "/readings", query="show=to-read")
        self.assertEqual(st, 200)
        self.assertIn(b"Coffee at Midnight", to_read_body)
        self.assertNotIn(b'id="work_1001"', to_read_body)

        st, _, all_works_body = call_wsgi(self.app, "GET", "/works")
        self.assertEqual(st, 200)
        self.assertIn(b'id="work_1001"', all_works_body)
        self.assertIn(b'id="work_1002"', all_works_body)

        st, _, search_body = call_wsgi(self.app, "GET", "/works/search", query="query=espresso")
        self.assertEqual(st, 200)
        self.assertIn(b"Coffee at Midnight", search_body)

        # Verify OpenDyslexic WOFF2 fonts & /healthz endpoint
        for font_file in (
            "OpenDyslexic-Regular.woff2",
            "OpenDyslexic-Italic.woff2",
            "OpenDyslexic-Bold.woff2",
            "OpenDyslexic-BoldItalic.woff2",
        ):
            st, hdrs, font_bytes = call_wsgi(self.app, "GET", f"/static/fonts/{font_file}")
            self.assertEqual(st, 200, font_file)
            self.assertIn("font/woff2", hdrs.get("Content-Type", ""))
            self.assertEqual(font_bytes[:4], b"wOF2")

        st, hdrs, health_json = call_wsgi(self.app, "GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertIn(b'"status": "ok"', health_json)

        st, _, sync_page = call_wsgi(self.app, "GET", "/sync")
        self.assertEqual(st, 200)
        self.assertIn(b"Sync Next 1 Work", sync_page)

        st, hdrs, api_json = call_wsgi(self.app, "GET", "/api/sync/status")
        self.assertEqual(st, 200)
        self.assertIn("application/json", hdrs.get("Content-Type", ""))
        self.assertIn(b'"works_count": 2', api_json)

    def test_one_at_a_time_pacing_and_failure_rotation(self) -> None:
        w1001 = parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001)
        w1002 = parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 1002)
        self.fake_client.works_payloads = {1001: w1001, 1002: w1002}
        self.fake_client.to_read_stubs = [
            MarkedWorkStub(work_id=1001, title=w1001["title"], chapters_count=2),
            MarkedWorkStub(work_id=1002, title=w1002["title"], chapters_count=1),
        ]

        # Cycle 1: #1001 fails transiently (max_downloads=1 default)
        self.fake_client.fail_work_ids.add(1001)
        r1 = self.sync_mgr.run_sync(trigger_source="scheduled")
        self.assertEqual(r1["downloaded_new"], 0)
        self.assertEqual(r1["errors_count"], 1)

        # Cycle 2: failure rotation deprioritizes #1001 so healthy #1002 downloads immediately!
        r2 = self.sync_mgr.run_sync(trigger_source="scheduled")
        self.assertEqual(r2["downloaded_new"], 1)
        self.assertIsNotNone(self.db.get_work(1002, include_chapters=False))
        self.assertIsNone(self.db.get_work(1001, include_chapters=False))

        # Cycle 3: #1001 recovers and downloads cleanly!
        self.fake_client.fail_work_ids.clear()
        r3 = self.sync_mgr.run_sync(trigger_source="scheduled")
        self.assertEqual(r3["downloaded_new"], 1)
        self.assertIsNotNone(self.db.get_work(1001, include_chapters=False))


if __name__ == "__main__":
    unittest.main()
