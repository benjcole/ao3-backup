"""End-to-end tests for multipart EPUB 2/3 uploading, parsing, AO3-sync isolation, metadata editing, and deletion."""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

from ao3_archive.app import create_app
from ao3_archive.db import ArchiveDB, WorkFilter
from ao3_archive.parser import parse_work_html
from ao3_archive.sync import SyncManager
from config import Config
from tests.test_parser import SAMPLE_SINGLE_CHAPTER_WORK_HTML
from tests.test_sync_and_webapp import FakeAO3Client, call_wsgi

TINY_1X1_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def build_sample_non_ao3_epub(num_chapters: int = 2) -> bytes:
    """Create a realistic non-AO3 EPUB archive with NCX TOC, metadata, chapters, and an embedded PNG."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            zipfile.ZipInfo("mimetype"),
            b"application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        zf.writestr(
            "META-INF/container.xml",
            b"""<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OPS/package.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>""",
        )

        zf.writestr("OPS/images/emblem.png", TINY_1X1_PNG)

        manifest_items = [
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
            '<item id="img1" href="images/emblem.png" media-type="image/png"/>',
        ]
        spine_refs = []
        nav_points = []

        for idx in range(1, num_chapters + 1):
            ch_title = f"Crimson Harbor Part {idx}"
            manifest_items.append(
                f'<item id="ch{idx}" href="text/ch{idx}.xhtml" media-type="application/xhtml+xml"/>'
            )
            spine_refs.append(f'<itemref idref="ch{idx}"/>')
            nav_points.append(
                f"""<navPoint id="np{idx}" playOrder="{idx}">
                  <navLabel><text>Chapter {idx}: {ch_title}</text></navLabel>
                  <content src="text/ch{idx}.xhtml"/>
                </navPoint>"""
            )
            img_tag = '<p><img src="../images/emblem.png" alt="Emblem"/></p>' if idx == 1 else ""
            zf.writestr(
                f"OPS/text/ch{idx}.xhtml",
                f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Chapter {idx}: {ch_title}</title></head>
<body>
  <h1>Chapter {idx}: {ch_title}</h1>
  {img_tag}
  <p>Aetherial compasses hummed beneath the obsidian lighthouse during voyage {idx} across the archipelago.</p>
</body>
</html>""".encode("utf-8"),
            )

        zf.writestr(
            "OPS/toc.ncx",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <docTitle><text>Voyage of the Obsidian Compass</text></docTitle>
  <navMap>{''.join(nav_points)}</navMap>
</ncx>""".encode("utf-8"),
        )

        zf.writestr(
            "OPS/package.opf",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:12345-obsidian-compass</dc:identifier>
    <dc:title>Voyage of the Obsidian Compass</dc:title>
    <dc:creator>Evelyn Vance</dc:creator>
    <dc:language>en-GB</dc:language>
    <dc:date>2025-08-19</dc:date>
    <dc:subject>Steampunk</dc:subject>
    <dc:subject>Naval Adventure</dc:subject>
    <dc:description>An airship captain charts an impossible sea beyond the storm wall.</dc:description>
  </metadata>
  <manifest>{''.join(manifest_items)}</manifest>
  <spine toc="ncx">{''.join(spine_refs)}</spine>
</package>""".encode("utf-8"),
        )

    return buf.getvalue()


def build_multipart_body(
    fields: dict[str, str],
    files: list[tuple[str, str, str, bytes]],
) -> tuple[str, bytes]:
    boundary = "----AO3ArchiveTestBoundary987654"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    for field_name, filename, content_type, data in files:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def call_multipart_wsgi(
    app: Any, path: str, content_type: str, raw_body: bytes
) -> tuple[int, dict[str, str], bytes]:
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(raw_body)),
        "CONTENT_TYPE": content_type,
        "wsgi.input": io.BytesIO(raw_body),
    }
    captured: dict[str, Any] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = {k: v for k, v in headers}

    body = b"".join(app(environ, start_response))
    return captured["status"], captured["headers"], body


class EPUBImportTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg = Config.from_env(data_dir=Path(self.tmp_dir.name))
        self.cfg.sync_on_startup = False
        self.db = ArchiveDB(self.cfg.db_path)
        self.fake_client = FakeAO3Client()
        self.sync_mgr = SyncManager(
            self.cfg,
            self.db,
            client_factory=lambda _c, _d: self.fake_client,  # type: ignore[return-value]
        )
        self.app = create_app(self.cfg, self.db, self.sync_mgr)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_import_non_ao3_epub_search_update_edit_and_sync_isolation(self) -> None:
        # Also seed one normal AO3 work to test source_type filtering & sync isolation
        self.db.upsert_work(parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 1002))

        # 1. GET /import page renders cleanly
        st, _, imp_page = call_wsgi(self.app, "GET", "/import")
        self.assertEqual(st, 200)
        self.assertIn(b"Import EPUB Books", imp_page)

        # 2. Upload non-AO3 2-chapter EPUB via multipart/form-data
        epub_v1 = build_sample_non_ao3_epub(num_chapters=2)
        ctype, body = build_multipart_body(
            fields={
                "fandom": "Published Novels",
                "rating": "Teen And Up Audiences",
                "extra_tags": "Airships, Favorite Novel",
                "source_label": "Personal EPUB Library",
                "update_if_exists": "1",
            },
            files=[("epub_files", "obsidian_compass.epub", "application/epub+zip", epub_v1)],
        )
        st, hdrs, _ = call_multipart_wsgi(self.app, "/import/epub", ctype, body)
        self.assertEqual(st, 303)
        self.assertEqual(hdrs.get("Location"), "/works/900000001?track=0")

        imported = self.db.get_work(900000001, include_chapters=True)
        assert imported is not None
        self.assertEqual(imported["source_type"], "epub")
        self.assertEqual(imported["source_label"], "Personal EPUB Library")
        self.assertEqual(imported["title"], "Voyage of the Obsidian Compass")
        self.assertEqual(imported["authors_display"], "Evelyn Vance")
        self.assertEqual(imported["rating"], "Teen And Up Audiences")
        self.assertIn("Published Novels", imported["tags"]["fandom"])
        self.assertIn("Steampunk", imported["tags"]["freeform"])
        self.assertIn("Airships", imported["tags"]["freeform"])
        self.assertEqual(len(imported["chapters"]), 2)
        self.assertEqual(imported["chapters"][0]["title"], "Crimson Harbor Part 1")
        # Embedded PNG illustration inlined as data:image/png;base64,...
        self.assertIn("data:image/png;base64,", imported["chapters"][0]["content_html"])

        # 3. FTS5 search & Book Source filter (ao3 vs epub)
        self.assertEqual(
            self.db.search_works(WorkFilter(query="archipelago"))["total"], 1
        )
        self.assertEqual(
            self.db.search_works(WorkFilter(source_type="epub"))["total"], 1
        )
        self.assertEqual(
            self.db.search_works(WorkFilter(source_type="ao3"))["total"], 1
        )

        # 4. Edit metadata & mark WIP -> verify AO3 WIP syncer completely ignores imported EPUBs!
        st, _, _ = call_wsgi(
            self.app,
            "POST",
            "/works/900000001/edit-meta",
            form={
                "title": "Voyage of the Obsidian Compass",
                "author_name": "Evelyn Vance",
                "rating": "Mature",
                "fandoms": "Published Novels, Steampunk Universe",
                "freeforms": "Steampunk, Ongoing Webnovel",
                "summary_text": "Updated custom summary.",
                "is_complete": "0",
            },
        )
        self.assertEqual(st, 303)
        sync_res = self.sync_mgr.run_sync(trigger_source="test", check_wips=True)
        self.assertEqual(sync_res["status"], "completed")
        self.assertEqual(sync_res["wips_checked"], 0)
        self.assertNotIn(900000001, self.fake_client.fetched_work_ids)

        # 5. Visit book, then re-import v2 EPUB with Chapter 3 -> updates in place & triggers New Chapters Unread!
        call_wsgi(self.app, "GET", "/works/900000001/chapters/2")
        epub_v2 = build_sample_non_ao3_epub(num_chapters=3)
        ctype2, body2 = build_multipart_body(
            fields={"update_if_exists": "1"},
            files=[("epub_files", "obsidian_compass_v2.epub", "application/epub+zip", epub_v2)],
        )
        st, hdrs, _ = call_multipart_wsgi(self.app, "/import/epub", ctype2, body2)
        self.assertEqual(st, 303)
        self.assertEqual(hdrs.get("Location"), "/works/900000001?track=0")

        updated_book = self.db.get_work(900000001, include_chapters=True)
        assert updated_book is not None
        self.assertEqual(updated_book["chapters_count"], 3)
        self.assertEqual(updated_book["reading"]["last_chapter_number"], 2)
        self.assertEqual(updated_book["unread_new_chapters"], 1)

        # 6. Delete imported book works, while deleting an AO3 backup work is refused
        st, _, _ = call_wsgi(self.app, "POST", "/works/1002/delete-imported")
        self.assertEqual(st, 303)
        self.assertIsNotNone(self.db.get_work(1002, include_chapters=False))

        st, _, _ = call_wsgi(self.app, "POST", "/works/900000001/delete-imported")
        self.assertEqual(st, 303)
        self.assertIsNone(self.db.get_work(900000001, include_chapters=False))


if __name__ == "__main__":
    unittest.main()
