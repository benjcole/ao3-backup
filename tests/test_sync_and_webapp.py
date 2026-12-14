"""Tests for SyncManager incremental Marked-for-Later sync, permanent retention, WIP updates, FTS5, and WSGI routes."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode
from xml.etree import ElementTree as ET

from ao3_archive.app import create_app, encode_ao3_tag
from ao3_archive.db import ArchiveDB, WorkFilter
from ao3_archive.parser import ChapterIndexEntry, MarkedWorkStub, parse_work_html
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
        self.fetched_single_chapters: list[tuple[int, int]] = []
        self.checked_index_ids: list[int] = []
        self.marked_for_later_calls: int = 0
        self.series_stubs_map: dict[int, list[MarkedWorkStub]] = {}

    def fetch_series_stubs(self, series_id: int) -> list[MarkedWorkStub]:
        return list(self.series_stubs_map.get(int(series_id), []))

    def fetch_marked_for_later(self) -> tuple[list[MarkedWorkStub], int]:
        self.marked_for_later_calls += 1
        return list(self.to_read_stubs), 0

    def fetch_chapter_index_entries(self, work_id: int) -> list[ChapterIndexEntry]:
        self.checked_index_ids.append(work_id)
        if work_id not in self.works_payloads:
            raise LookupError(f"Work {work_id} 404")
        w = self.works_payloads[work_id]
        return [
            ChapterIndexEntry(
                chapter_number=int(ch["chapter_number"]),
                ao3_chapter_id=int(ch["ao3_chapter_id"]) if ch.get("ao3_chapter_id") else None,
                title=str(ch.get("title") or ""),
                published_at=str(ch.get("published_at") or w.get("updated_at") or ""),
            )
            for ch in (w.get("chapters") or [])
        ]

    def fetch_single_chapter(
        self,
        work_id: int,
        ao3_chapter_id: int,
        expected_chapter_number: int,
        published_at: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        self.fetched_single_chapters.append((work_id, ao3_chapter_id))
        w = self.works_payloads[work_id]
        for ch in w.get("chapters") or []:
            if ch.get("ao3_chapter_id") == ao3_chapter_id:
                # Simulate AO3 chapter > 1 page where work-level summary/start_notes are omitted
                meta_only = dict(w, summary_html="", start_notes_html="", chapters=[ch])
                ch_copy = dict(ch, chapter_number=expected_chapter_number)
                if published_at:
                    ch_copy["published_at"] = published_at
                return meta_only, ch_copy
        raise LookupError(f"Chapter {ao3_chapter_id} not found")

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
    json_body: dict[str, Any] | None = None,
    cookies: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        ctype = "application/json"
    elif form is not None:
        body_bytes = urlencode(form).encode("utf-8")
        ctype = "application/x-www-form-urlencoded"
    else:
        body_bytes = b""
        ctype = ""
    decoded_path = unquote(path)
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": decoded_path.encode("utf-8").decode("latin-1"),
        "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(body_bytes)),
        "CONTENT_TYPE": ctype,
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
        # Quick-wins-first ordering fetches 3,800-word #1002 ahead of 14,250-word #1001
        self.assertEqual(self.fake_client.fetched_work_ids, [1002, 1001])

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

        for fav_path in ("/favicon.ico", "/static/favicon.svg"):
            st, hdrs, fav_bytes = call_wsgi(self.app, "GET", fav_path)
            self.assertEqual(st, 200, fav_path)
            self.assertIn(b"<svg", fav_bytes)

        st, _, sync_page = call_wsgi(self.app, "GET", "/sync")
        self.assertEqual(st, 200)
        self.assertIn(b"Sync Next 1 Work", sync_page)
        self.assertIn(b'name="default_font"', sync_page)
        self.assertIn(b'name="default_font_size"', sync_page)

        # Save custom Font Family and numeric Font Size via Sync & Settings
        st, hdrs, _ = call_wsgi(
            self.app,
            "POST",
            "/sync/settings",
            form={
                "default_font": "serif",
                "default_font_size": "24",
                "default_skin": "reversi",
                "check_wips_on_sync": "1",
            },
        )
        self.assertEqual(st, 303)
        self.assertEqual(self.db.get_setting("default_font"), "serif")
        self.assertEqual(self.db.get_setting("default_font_size"), "24")

        # Verify server-wide font & numeric px apply automatically across pages even without cookies
        st, _, reader_body = call_wsgi(self.app, "GET", "/works/1001")
        self.assertEqual(st, 200)
        self.assertIn(b'data-server-font-px="24"', reader_body)
        self.assertIn(b"--ao3-base-size: 24px;", reader_body)
        self.assertIn(b"Georgia", reader_body)

        # Verify responsive unbroken-string CSS rules exist in ao3.css
        _, _, main_css = call_wsgi(self.app, "GET", "/static/css/ao3.css")
        self.assertIn(b"overflow-wrap: anywhere;", main_css)
        self.assertIn(b".fandom-grid", main_css)
        self.assertIn(b".chapter-jump-popover", main_css)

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

    def test_quick_wins_ordering_cached_catchup_and_adaptive_schedule(self) -> None:
        mega = parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001)
        mega["words"] = 950_000
        short = parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 1002)
        short["words"] = 12_000
        self.fake_client.works_payloads = {1001: mega, 1002: short}
        # Mega-fic appears FIRST on Marked for Later, short fic appears SECOND
        self.fake_client.to_read_stubs = [
            MarkedWorkStub(work_id=1001, title=mega["title"], chapters_count=2, words=950_000),
            MarkedWorkStub(work_id=1002, title=short["title"], chapters_count=1, words=12_000),
        ]

        # Startup scan: pulls quick win (#1002, 12k words) FIRST and caches #1001 in queue!
        r1 = self.sync_mgr.run_sync(trigger_source="startup")
        self.assertEqual(r1["downloaded_new"], 1)
        self.assertEqual(r1["pending_queue_count"], 1)
        self.assertEqual(self.fake_client.marked_for_later_calls, 1)
        self.assertIsNotNone(self.db.get_work(1002, include_chapters=False))
        self.assertIsNone(self.db.get_work(1001, include_chapters=False))

        # Scheduler sees 1 pending item -> Catch-Up Mode (~3-3.5 min wait, next trigger='catchup')
        eff = self.sync_mgr.get_effective_credentials()
        wait_s, mode_label, next_trig = self.sync_mgr._compute_next_schedule(eff)
        self.assertIn("Catch-Up (1 queued)", mode_label)
        self.assertEqual(next_trig, "catchup")
        self.assertLess(wait_s, 300)

        # Catch-Up pull: SKIPS Marked for Later scan (still 1 call total!) and downloads #1001
        r2 = self.sync_mgr.run_sync(trigger_source="catchup")
        self.assertEqual(r2["downloaded_new"], 1)
        self.assertEqual(r2["pending_queue_count"], 0)
        self.assertEqual(self.fake_client.marked_for_later_calls, 1)  # No redundant list scan!
        self.assertIsNotNone(self.db.get_work(1001, include_chapters=False))

        # Queue is now empty -> Idle Mode (~30 min wait)
        idle_wait, idle_label, idle_trig = self.sync_mgr._compute_next_schedule(eff)
        self.assertEqual(idle_label, "Idle (Up to date)")
        self.assertEqual(idle_trig, "scheduled")
        self.assertGreaterEqual(idle_wait, 30 * 60)

    def test_incremental_single_chapter_delta_sync_for_large_wip(self) -> None:
        # Seed a 3-chapter WIP with real ao3_chapter_id values
        w3 = parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001)
        w3["chapters"].append(
            {
                "chapter_number": 3,
                "ao3_chapter_id": 90003,
                "title": "Bridge at Dusk",
                "published_at": "2026-12-13",
                "summary_html": "",
                "start_notes_html": "",
                "end_notes_html": "",
                "content_html": "<p>Lanterns flickered along the canal.</p>",
                "words": 1800,
            }
        )
        w3["chapters_count"] = 3
        w3["chapters_expected"] = 5
        w3["is_complete"] = False
        self.db.upsert_work(w3, on_ao3_to_read=True)

        # Author posts Chapter 4 on AO3!
        w4 = dict(w3)
        w4["chapters"] = list(w3["chapters"]) + [
            {
                "chapter_number": 4,
                "ao3_chapter_id": 90004,
                "title": "The Final Gear",
                "published_at": "2026-12-14",
                "summary_html": "<p>Climax in the observatory.</p>",
                "start_notes_html": "",
                "end_notes_html": "",
                "content_html": "<p>Chronometer crystals resonated across Piltover.</p>",
                "words": 2400,
            }
        ]
        w4["chapters_count"] = 4
        w4["words"] = 18_450
        w4["updated_at"] = "2026-12-14"
        self.fake_client.works_payloads = {1001: w4}
        self.fake_client.to_read_stubs = [
            MarkedWorkStub(
                work_id=1001,
                title=w4["title"],
                updated_date="2026-12-14",
                chapters_count=4,
                chapters_expected=5,
                words=18_450,
            )
        ]

        res = self.sync_mgr.run_sync(trigger_source="scheduled")
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["updated_existing"], 1)

        # Verify ONLY Chapter 4 was fetched — full multi-chapter fetch_work was NOT called!
        self.assertEqual(self.fake_client.fetched_work_ids, [])
        self.assertEqual(self.fake_client.fetched_single_chapters, [(1001, 90004)])

        saved = self.db.get_work(1001, include_chapters=True)
        assert saved is not None
        self.assertEqual(saved["chapters_count"], 4)
        self.assertEqual(len(saved["chapters"]), 4)
        # Work-level summary & start_notes from Chapter 1 must remain intact!
        self.assertIn("Rain falls across the bridge", saved["summary_html"])
        self.assertIn("winter solstice week", saved["start_notes_html"])
        # FTS5 finds prose from BOTH old Chapter 1 and delta-fetched Chapter 4!
        self.assertEqual(self.db.search_works(WorkFilter(query="observatory"))["total"], 1)
        self.assertEqual(self.db.search_works(WorkFilter(query="Chronometer"))["total"], 1)

    def test_overflow_wbr_scroll_sync_pwa_skins_series_and_backup(self) -> None:
        # 1. Seed a work whose chapter has a giant unbroken laugh/dash line + &nbsp; run + long href
        w = parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001)
        w["chapters"][1]["content_html"] = (
            '<p>&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<em>"HAHAHAHAHAHAHAHAHAHAHAHAHAHAHAHAHAHA!"</em></p>'
            "<p>------------------------------------------------------------------------</p>"
            '<p><a href="/works/1001/very_long_attribute_url_that_must_stay_intact_1234567890">Link</a></p>'
        )
        self.db.upsert_work(w, on_ao3_to_read=True)

        st, _, ch_body = call_wsgi(self.app, "GET", "/works/1001/chapters/2")
        self.assertEqual(st, 200)
        # Cache-busting ?v= query string on CSS links (bypasses Cloudflare & mobile browser stale cache)
        self.assertIn(b"/static/css/ao3.css?v=", ch_body)
        # Long unbroken tokens get <wbr> soft breaks while HTML tag attributes stay untouched!
        self.assertIn(b'"HAHAHAHAHAH<wbr>', ch_body)
        self.assertIn(b"------------<wbr>------------", ch_body)
        self.assertIn(
            b'href="/works/1001/very_long_attribute_url_that_must_stay_intact_1234567890"',
            ch_body,
        )
        self.assertNotIn(b"&nbsp;&nbsp;&nbsp;&nbsp;", ch_body)
        # Reading progress bar & estimated read time present
        self.assertIn(b'id="reading-progress-bar"', ch_body)
        self.assertIn(b"min read", ch_body)

        # 2. Cross-device mid-chapter scroll sync API & resume banner
        st, _, prog_json = call_wsgi(
            self.app,
            "POST",
            "/api/works/1001/progress",
            json_body={"chapter_number": 2, "scroll_percent": 64.4},
        )
        self.assertEqual(st, 200)
        self.assertIn(b'"ok": true', prog_json)

        st, _, ch_resume = call_wsgi(self.app, "GET", "/works/1001/chapters/2")
        self.assertEqual(st, 200)
        self.assertIn(b"Jump to 64%", ch_resume)

        # 3. "New Chapters Unread" shelf when WIP adds Chapter 3 after user read Chapter 2
        w_updated = dict(w)
        w_updated["chapters"] = list(w["chapters"]) + [
            {
                "chapter_number": 3,
                "ao3_chapter_id": 90003,
                "title": "New Horizon",
                "published_at": "2026-12-14",
                "summary_html": "",
                "start_notes_html": "",
                "end_notes_html": "",
                "content_html": "<p>Brand new unread chapter!</p>",
                "words": 1500,
            }
        ]
        w_updated["chapters_count"] = 3
        self.db.upsert_work(w_updated, on_ao3_to_read=True)

        st, _, home_body = call_wsgi(self.app, "GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"New Chapters Unread", home_body)
        self.assertIn(b"+1 new ch!", home_body)

        # 4. Custom Line Height, Paragraph Spacing, Sepia & OLED Skins
        for skin_css in ("/static/css/skin-sepia.css", "/static/css/skin-oled.css"):
            st, _, css_bytes = call_wsgi(self.app, "GET", skin_css)
            self.assertEqual(st, 200, skin_css)
            self.assertGreater(len(css_bytes), 100)

        st, _, _ = call_wsgi(
            self.app,
            "POST",
            "/sync/settings",
            form={
                "default_font": "opendyslexic",
                "default_font_size": "21",
                "default_line_height": "2.35",
                "default_para_spacing": "2.4",
                "default_skin": "oled",
            },
        )
        self.assertEqual(st, 303)
        st, _, styled_home = call_wsgi(self.app, "GET", "/")
        self.assertIn(b"--ao3-reader-line-height: 2.35;", styled_home)
        self.assertIn(b"--ao3-para-spacing: 2.4em;", styled_home)
        self.assertIn(b"/static/css/skin-oled.css?v=", styled_home)

        # 5. PWA Manifest & Offline Service Worker
        st, hdrs, manifest_bytes = call_wsgi(self.app, "GET", "/manifest.webmanifest")
        self.assertEqual(st, 200)
        self.assertIn("manifest+json", hdrs.get("Content-Type", ""))
        self.assertIn(b'"display": "standalone"', manifest_bytes)

        st, hdrs, sw_bytes = call_wsgi(self.app, "GET", "/sw.js")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Service-Worker-Allowed"), "/")
        self.assertIn(b"PRECACHE_URLS", sw_bytes)

        # 6. Online SQLite Backup Download & Series Auto-Complete Queueing
        st, hdrs, sqlite_bytes = call_wsgi(self.app, "GET", "/sync/backup.sqlite3")
        self.assertEqual(st, 200)
        self.assertEqual(sqlite_bytes[:16], b"SQLite format 3\x00")
        with tempfile.NamedTemporaryFile(suffix=".sqlite3") as tmp_f:
            tmp_f.write(sqlite_bytes)
            tmp_f.flush()
            bcon = sqlite3.connect(tmp_f.name)
            cnt = bcon.execute("SELECT COUNT(*) FROM works").fetchone()[0]
            bcon.close()
            self.assertEqual(cnt, 1)

        w999 = parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 999)
        self.fake_client.works_payloads[999] = w999
        self.fake_client.series_stubs_map[555] = [
            MarkedWorkStub(work_id=999, title="Part 1", chapters_count=1, words=3800),
            MarkedWorkStub(work_id=1001, title="Part 2", chapters_count=3, words=15750),
        ]
        info = self.sync_mgr.queue_series_works(555, start_sync=False)
        self.assertEqual(info["total_in_series"], 2)
        self.assertEqual(info["already_archived"], 1)
        self.assertEqual(info["queued_count"], 1)

        # 7. Remove from Reading History & Reset all per-book user state without deleting the book
        self.db.give_local_kudos(1001)
        self.db.save_bookmark(1001, notes="Temp note", bookmarker_tags="TempTag", is_rec=True)
        self.db.toggle_marked_for_later_local(1001, False)

        # Confirm it appears in Reading History with "Remove from History & Reset" button
        st, _, hist_before = call_wsgi(self.app, "GET", "/readings", query="show=history")
        self.assertEqual(st, 200)
        self.assertIn(b'id="work_1001"', hist_before)
        self.assertIn(b"Remove from History &amp; Reset", hist_before)

        # Trigger reset
        st, hdrs, _ = call_wsgi(
            self.app,
            "POST",
            "/works/1001/reset",
            form={"next": "/works/1001/chapters/2"},
        )
        self.assertEqual(st, 303)
        # Redirects away from /works/1001 so it doesn't immediately record a new visit!
        self.assertEqual(hdrs.get("Location"), "/readings?show=history")

        # Late unload scroll beacon after reset must NOT resurrect visit_count or scroll_percent
        call_wsgi(
            self.app,
            "POST",
            "/api/works/1001/progress",
            json_body={"chapter_number": 2, "scroll_percent": 77.0},
        )

        # Verify Reading History is now empty, all user state is reset, AND the book & chapters remain archived!
        st, _, hist_after = call_wsgi(self.app, "GET", "/readings", query="show=history")
        self.assertEqual(st, 200)
        self.assertNotIn(b'id="work_1001"', hist_after)

        reset_work = self.db.get_work(1001, include_chapters=True)
        assert reset_work is not None
        self.assertEqual(len(reset_work["chapters"]), 3)
        self.assertIsNone(reset_work["bookmark"])
        self.assertEqual(reset_work["ao3_last_visited_text"], "")
        self.assertEqual(reset_work["reading"]["visit_count"], 0)
        self.assertEqual(reset_work["reading"]["last_chapter_number"], 1)
        self.assertEqual(reset_work["reading"]["last_scroll_percent"], 0.0)
        self.assertEqual(reset_work["reading"]["local_kudos"], 0)
        self.assertEqual(reset_work["reading"]["marked_for_later_local"], 1)


if __name__ == "__main__":
    unittest.main()
