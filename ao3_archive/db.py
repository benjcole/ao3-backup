"""SQLite database layer with FTS5 search, faceted AO3 tag filtering, reading history, and bookmarks."""

from __future__ import annotations

import contextlib
import html
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TAG_TYPES = (
    "rating",
    "warning",
    "category",
    "fandom",
    "relationship",
    "character",
    "freeform",
)

SORT_COLUMNS = {
    "revised_at": "COALESCE(NULLIF(w.updated_at, ''), NULLIF(w.published_at, ''), w.last_synced_at) DESC, w.work_id DESC",
    "synced_at": "w.first_synced_at DESC, w.work_id DESC",
    "created_at": "COALESCE(NULLIF(w.published_at, ''), w.first_synced_at) DESC, w.work_id DESC",
    "title_to_sort_on": "LOWER(w.title) ASC, w.work_id ASC",
    "authors_to_sort_on": "LOWER(w.authors_display) ASC, LOWER(w.title) ASC",
    "word_count": "w.words DESC, w.work_id DESC",
    "hits": "w.ao3_hits DESC, w.work_id DESC",
    "kudos_count": "w.ao3_kudos DESC, w.work_id DESC",
    "bookmarks_count": "w.ao3_bookmarks DESC, w.work_id DESC",
    "comments_count": "w.ao3_comments DESC, w.work_id DESC",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def strip_html_to_text(raw_html: str | None) -> str:
    if not raw_html:
        return ""
    text = _TAG_STRIP_RE.sub(" ", raw_html)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


@dataclass
class WorkFilter:
    """Represents AO3's sidebar & advanced search filter query."""

    query: str = ""
    title: str = ""
    author: str = ""
    tag_name: str = ""  # Primary tag when viewing /tags/<tag>/works
    series_id: int | None = None
    only_bookmarked: bool = False
    only_recs: bool = False
    only_to_read_local: bool = False
    only_on_ao3_to_read: bool = False
    only_history: bool = False
    source_type: str = ""  # "" (all), "ao3" (AO3 only), "epub" (Imported EPUBs only)
    complete: str = ""  # "" (all), "T" (complete only), "F" (WIP only)
    crossover: str = ""  # "" (all), "T" (crossovers >1 fandom), "F" (single fandom)
    words_from: int | None = None
    words_to: int | None = None
    date_from: str = ""
    date_to: str = ""
    language: str = ""
    sort_column: str = "revised_at"
    include_tags: dict[str, list[str]] = field(default_factory=dict)
    exclude_tags: dict[str, list[str]] = field(default_factory=dict)
    other_tag_names: list[str] = field(default_factory=list)
    excluded_tag_names: list[str] = field(default_factory=list)
    page: int = 1
    per_page: int = 20


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS works (
    work_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    authors_display TEXT NOT NULL DEFAULT 'Anonymous',
    rating TEXT NOT NULL DEFAULT 'Not Rated',
    warning_summary TEXT NOT NULL DEFAULT 'No Archive Warnings Apply',
    category_summary TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'English',
    words INTEGER NOT NULL DEFAULT 0,
    chapters_count INTEGER NOT NULL DEFAULT 1,
    chapters_expected INTEGER,
    is_complete INTEGER NOT NULL DEFAULT 1,
    is_restricted INTEGER NOT NULL DEFAULT 0,
    published_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    ao3_kudos INTEGER NOT NULL DEFAULT 0,
    ao3_comments INTEGER NOT NULL DEFAULT 0,
    ao3_bookmarks INTEGER NOT NULL DEFAULT 0,
    ao3_hits INTEGER NOT NULL DEFAULT 0,
    summary_html TEXT NOT NULL DEFAULT '',
    start_notes_html TEXT NOT NULL DEFAULT '',
    end_notes_html TEXT NOT NULL DEFAULT '',
    workskin_css TEXT NOT NULL DEFAULT '',
    on_ao3_to_read INTEGER NOT NULL DEFAULT 1,
    ao3_last_visited_text TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'ao3',
    source_label TEXT NOT NULL DEFAULT '',
    first_synced_at TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS work_authors (
    work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    author_name TEXT NOT NULL,
    pseud_name TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (work_id, pseud_name, author_name)
);
CREATE INDEX IF NOT EXISTS idx_work_authors_name ON work_authors(author_name);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    tag_type TEXT NOT NULL,
    UNIQUE(name, tag_type)
);
CREATE INDEX IF NOT EXISTS idx_tags_name ON tags(name);
CREATE INDEX IF NOT EXISTS idx_tags_type ON tags(tag_type);

CREATE TABLE IF NOT EXISTS work_tags (
    work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (work_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_work_tags_tag ON work_tags(tag_id, work_id);

CREATE TABLE IF NOT EXISTS series (
    series_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_series (
    work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    series_id INTEGER NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
    part_number INTEGER NOT NULL DEFAULT 1,
    prev_work_id INTEGER,
    next_work_id INTEGER,
    PRIMARY KEY (work_id, series_id)
);

CREATE TABLE IF NOT EXISTS chapters (
    work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    chapter_number INTEGER NOT NULL,
    ao3_chapter_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    summary_html TEXT NOT NULL DEFAULT '',
    start_notes_html TEXT NOT NULL DEFAULT '',
    end_notes_html TEXT NOT NULL DEFAULT '',
    content_html TEXT NOT NULL DEFAULT '',
    words INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (work_id, chapter_number)
);
CREATE INDEX IF NOT EXISTS idx_chapters_ao3_id ON chapters(work_id, ao3_chapter_id);

CREATE VIRTUAL TABLE IF NOT EXISTS works_fts USING fts5(
    work_id UNINDEXED,
    title,
    authors,
    tags,
    summary,
    body_text,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS reading_state (
    work_id INTEGER PRIMARY KEY REFERENCES works(work_id) ON DELETE CASCADE,
    last_chapter_number INTEGER NOT NULL DEFAULT 1,
    last_ao3_chapter_id INTEGER,
    visit_count INTEGER NOT NULL DEFAULT 0,
    last_read_at TEXT NOT NULL DEFAULT '',
    marked_for_later_local INTEGER NOT NULL DEFAULT 1,
    is_finished_reading INTEGER NOT NULL DEFAULT 0,
    local_kudos INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bookmarks (
    work_id INTEGER PRIMARY KEY REFERENCES works(work_id) ON DELETE CASCADE,
    notes TEXT NOT NULL DEFAULT '',
    bookmarker_tags TEXT NOT NULL DEFAULT '',
    is_rec INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    trigger_source TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'running',
    found_on_to_read INTEGER NOT NULL DEFAULT 0,
    downloaded_new INTEGER NOT NULL DEFAULT 0,
    updated_existing INTEGER NOT NULL DEFAULT 0,
    wips_checked INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    log_text TEXT NOT NULL DEFAULT ''
);
"""


def _sanitize_fts_query(raw_query: str) -> str:
    """Convert user search string into a safe SQLite FTS5 query."""
    cleaned = raw_query.strip()
    if not cleaned:
        return ""
    # Preserve simple quoted phrases while stripping unbalanced/special FTS syntax chars
    phrases = re.findall(r'"([^"]+)"', cleaned)
    remainder = re.sub(r'"[^"]*"', " ", cleaned)
    tokens = re.findall(r"[\w']+", remainder, flags=re.UNICODE)
    parts: list[str] = []
    for phrase in phrases:
        p_tokens = re.findall(r"[\w']+", phrase, flags=re.UNICODE)
        if p_tokens:
            parts.append('"' + " ".join(p_tokens) + '"')
    for tok in tokens:
        if tok.upper() in ("AND", "OR", "NOT"):
            continue
        parts.append(f'"{tok}"*')
    return " AND ".join(parts)


class ArchiveDB:
    """Thread-safe SQLite repository for the local AO3 archive."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextlib.contextmanager
    def connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Safe idempotent column migrations for existing databases
            existing_work_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(works)").fetchall()
            }
            if "source_type" not in existing_work_cols:
                conn.execute(
                    "ALTER TABLE works ADD COLUMN source_type TEXT NOT NULL DEFAULT 'ao3'"
                )
            if "source_label" not in existing_work_cols:
                conn.execute(
                    "ALTER TABLE works ADD COLUMN source_label TEXT NOT NULL DEFAULT ''"
                )
            existing_rs_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(reading_state)").fetchall()
            }
            if "last_scroll_percent" not in existing_rs_cols:
                conn.execute(
                    "ALTER TABLE reading_state ADD COLUMN last_scroll_percent REAL NOT NULL DEFAULT 0.0"
                )
            if "last_read_chapters_count" not in existing_rs_cols:
                conn.execute(
                    "ALTER TABLE reading_state ADD COLUMN last_read_chapters_count INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    """
                    UPDATE reading_state
                    SET last_read_chapters_count = COALESCE(
                        (SELECT w.chapters_count FROM works w WHERE w.work_id = reading_state.work_id),
                        0
                    )
                    WHERE visit_count > 0 AND last_read_chapters_count = 0
                    """
                )

    # ------------------------------------------------------------------
    # Settings & Sync Run Logging
    # ------------------------------------------------------------------
    def get_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_settings(self, values: dict[str, str]) -> None:
        with self.connect() as conn:
            for k, v in values.items():
                conn.execute(
                    """
                    INSERT INTO app_settings(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (k, v),
                )

    def create_sync_run(self, trigger_source: str = "manual") -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_runs(started_at, trigger_source, status)
                VALUES (?, ?, 'running')
                """,
                (now, trigger_source),
            )
            return int(cur.lastrowid)

    def finish_sync_run(
        self,
        run_id: int,
        *,
        status: str,
        found_on_to_read: int = 0,
        downloaded_new: int = 0,
        updated_existing: int = 0,
        wips_checked: int = 0,
        errors_count: int = 0,
        log_text: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE sync_runs
                SET finished_at = ?,
                    status = ?,
                    found_on_to_read = ?,
                    downloaded_new = ?,
                    updated_existing = ?,
                    wips_checked = ?,
                    errors_count = ?,
                    log_text = ?
                WHERE id = ?
                """,
                (
                    utc_now_iso(),
                    status,
                    found_on_to_read,
                    downloaded_new,
                    updated_existing,
                    wips_checked,
                    errors_count,
                    log_text,
                    run_id,
                ),
            )

    def get_recent_sync_runs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Saving / Updating Parsed AO3 Works
    # ------------------------------------------------------------------
    def upsert_work(
        self,
        work_data: dict[str, Any],
        *,
        on_ao3_to_read: bool | None = None,
        ao3_last_visited_text: str | None = None,
    ) -> str:
        """
        Insert or update a full parsed AO3 work with authors, tags, series, chapters, and FTS5 index.
        Returns 'inserted' or 'updated'.
        """
        work_id = int(work_data["work_id"])
        now = utc_now_iso()

        authors: list[dict[str, str]] = work_data.get("authors") or [
            {"author_name": "Anonymous", "pseud_name": "Anonymous"}
        ]
        authors_display = ", ".join(
            (
                f"{a['pseud_name']} ({a['author_name']})"
                if a.get("pseud_name")
                and a.get("author_name")
                and a["pseud_name"] != a["author_name"]
                else (a.get("pseud_name") or a.get("author_name") or "Anonymous")
            )
            for a in authors
        )

        tags_by_type: dict[str, list[str]] = work_data.get("tags") or {}
        ratings = tags_by_type.get("rating") or [work_data.get("rating") or "Not Rated"]
        warnings = tags_by_type.get("warning") or ["No Archive Warnings Apply"]
        categories = tags_by_type.get("category") or []

        chapters: list[dict[str, Any]] = work_data.get("chapters") or []
        chapters_count = max(
            int(work_data.get("chapters_count") or len(chapters) or 1),
            len(chapters) or 1,
        )
        chapters_expected = work_data.get("chapters_expected")
        if chapters_expected is not None:
            chapters_expected = int(chapters_expected)
        is_complete = int(
            bool(
                work_data.get(
                    "is_complete",
                    chapters_expected is not None and chapters_count >= chapters_expected,
                )
            )
        )

        words = int(work_data.get("words") or 0)
        if words <= 0 and chapters:
            words = sum(int(ch.get("words") or 0) for ch in chapters)

        with self.connect() as conn:
            existing = conn.execute(
                "SELECT work_id, first_synced_at, on_ao3_to_read, ao3_last_visited_text, source_type, source_label FROM works WHERE work_id = ?",
                (work_id,),
            ).fetchone()

            first_synced = existing["first_synced_at"] if existing else now
            source_type = (
                str(work_data.get("source_type") or "")
                or (existing["source_type"] if existing else "")
                or "ao3"
            )
            source_label = (
                str(work_data.get("source_label") or "")
                if "source_label" in work_data
                else (existing["source_label"] if existing else "")
            )
            to_read_flag = (
                0
                if source_type != "ao3"
                else (
                    int(on_ao3_to_read)
                    if on_ao3_to_read is not None
                    else (int(existing["on_ao3_to_read"]) if existing else 1)
                )
            )
            visited_text = (
                ao3_last_visited_text
                if ao3_last_visited_text is not None
                else (existing["ao3_last_visited_text"] if existing else "")
            )

            conn.execute(
                """
                INSERT INTO works (
                    work_id, title, authors_display, rating, warning_summary, category_summary,
                    language, words, chapters_count, chapters_expected, is_complete, is_restricted,
                    published_at, updated_at, ao3_kudos, ao3_comments, ao3_bookmarks, ao3_hits,
                    summary_html, start_notes_html, end_notes_html, workskin_css,
                    on_ao3_to_read, ao3_last_visited_text, source_type, source_label,
                    first_synced_at, last_synced_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?
                )
                ON CONFLICT(work_id) DO UPDATE SET
                    title = excluded.title,
                    authors_display = excluded.authors_display,
                    rating = excluded.rating,
                    warning_summary = excluded.warning_summary,
                    category_summary = excluded.category_summary,
                    language = excluded.language,
                    words = excluded.words,
                    chapters_count = excluded.chapters_count,
                    chapters_expected = excluded.chapters_expected,
                    is_complete = excluded.is_complete,
                    is_restricted = excluded.is_restricted,
                    published_at = excluded.published_at,
                    updated_at = excluded.updated_at,
                    ao3_kudos = excluded.ao3_kudos,
                    ao3_comments = excluded.ao3_comments,
                    ao3_bookmarks = excluded.ao3_bookmarks,
                    ao3_hits = excluded.ao3_hits,
                    summary_html = excluded.summary_html,
                    start_notes_html = excluded.start_notes_html,
                    end_notes_html = excluded.end_notes_html,
                    workskin_css = excluded.workskin_css,
                    on_ao3_to_read = excluded.on_ao3_to_read,
                    ao3_last_visited_text = CASE
                        WHEN excluded.ao3_last_visited_text != '' THEN excluded.ao3_last_visited_text
                        ELSE works.ao3_last_visited_text
                    END,
                    source_type = excluded.source_type,
                    source_label = CASE
                        WHEN excluded.source_label != '' THEN excluded.source_label
                        ELSE works.source_label
                    END,
                    last_synced_at = excluded.last_synced_at
                """,
                (
                    work_id,
                    work_data.get("title") or f"Untitled Work #{work_id}",
                    authors_display,
                    ratings[0],
                    ", ".join(warnings),
                    ", ".join(categories),
                    work_data.get("language") or "English",
                    words,
                    chapters_count,
                    chapters_expected,
                    is_complete,
                    int(bool(work_data.get("is_restricted", False))),
                    work_data.get("published_at") or "",
                    work_data.get("updated_at") or work_data.get("published_at") or "",
                    int(work_data.get("ao3_kudos") or 0),
                    int(work_data.get("ao3_comments") or 0),
                    int(work_data.get("ao3_bookmarks") or 0),
                    int(work_data.get("ao3_hits") or 0),
                    work_data.get("summary_html") or "",
                    work_data.get("start_notes_html") or "",
                    work_data.get("end_notes_html") or "",
                    work_data.get("workskin_css") or "",
                    to_read_flag,
                    visited_text,
                    source_type,
                    source_label,
                    first_synced,
                    now,
                ),
            )

            # Authors
            conn.execute("DELETE FROM work_authors WHERE work_id = ?", (work_id,))
            for pos, author in enumerate(authors):
                a_name = (author.get("author_name") or "Anonymous").strip()
                p_name = (author.get("pseud_name") or a_name).strip()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO work_authors(work_id, author_name, pseud_name, position)
                    VALUES (?, ?, ?, ?)
                    """,
                    (work_id, a_name, p_name, pos),
                )

            # Tags
            conn.execute("DELETE FROM work_tags WHERE work_id = ?", (work_id,))
            normalized_tags: dict[str, list[str]] = {
                "rating": ratings,
                "warning": warnings,
                "category": categories,
                "fandom": tags_by_type.get("fandom") or [],
                "relationship": tags_by_type.get("relationship") or [],
                "character": tags_by_type.get("character") or [],
                "freeform": tags_by_type.get("freeform") or [],
            }
            all_tag_strings: list[str] = []
            for t_type in TAG_TYPES:
                for pos, raw_tag in enumerate(normalized_tags.get(t_type) or []):
                    tag_name = raw_tag.strip()
                    if not tag_name:
                        continue
                    all_tag_strings.append(tag_name)
                    conn.execute(
                        "INSERT OR IGNORE INTO tags(name, tag_type) VALUES (?, ?)",
                        (tag_name, t_type),
                    )
                    tag_row = conn.execute(
                        "SELECT id FROM tags WHERE name = ? AND tag_type = ?",
                        (tag_name, t_type),
                    ).fetchone()
                    if tag_row:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO work_tags(work_id, tag_id, position)
                            VALUES (?, ?, ?)
                            """,
                            (work_id, tag_row["id"], pos),
                        )

            # Series
            conn.execute("DELETE FROM work_series WHERE work_id = ?", (work_id,))
            for s in work_data.get("series") or []:
                s_id = int(s["series_id"])
                s_title = (s.get("title") or f"Series #{s_id}").strip()
                conn.execute(
                    """
                    INSERT INTO series(series_id, title) VALUES (?, ?)
                    ON CONFLICT(series_id) DO UPDATE SET title = excluded.title
                    """,
                    (s_id, s_title),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO work_series(
                        work_id, series_id, part_number, prev_work_id, next_work_id
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        work_id,
                        s_id,
                        int(s.get("part_number") or 1),
                        int(s["prev_work_id"]) if s.get("prev_work_id") else None,
                        int(s["next_work_id"]) if s.get("next_work_id") else None,
                    ),
                )

            # Chapters
            conn.execute("DELETE FROM chapters WHERE work_id = ?", (work_id,))
            chapter_texts: list[str] = []
            for idx, ch in enumerate(chapters, start=1):
                ch_num = int(ch.get("chapter_number") or idx)
                ch_html = ch.get("content_html") or ""
                ch_plain = strip_html_to_text(ch_html)
                ch_words = int(ch.get("words") or len(ch_plain.split()))
                chapter_texts.append(
                    " ".join(
                        filter(
                            None,
                            [
                                ch.get("title") or "",
                                strip_html_to_text(ch.get("summary_html")),
                                strip_html_to_text(ch.get("start_notes_html")),
                                ch_plain,
                                strip_html_to_text(ch.get("end_notes_html")),
                            ],
                        )
                    )
                )
                conn.execute(
                    """
                    INSERT INTO chapters (
                        work_id, chapter_number, ao3_chapter_id, title, published_at,
                        summary_html, start_notes_html, end_notes_html, content_html, words
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        work_id,
                        ch_num,
                        int(ch["ao3_chapter_id"]) if ch.get("ao3_chapter_id") else None,
                        ch.get("title") or "",
                        ch.get("published_at") or "",
                        ch.get("summary_html") or "",
                        ch.get("start_notes_html") or "",
                        ch.get("end_notes_html") or "",
                        ch_html,
                        ch_words,
                    ),
                )

            # Ensure reading_state exists (preserve user's reading progress!)
            conn.execute(
                """
                INSERT INTO reading_state(work_id, marked_for_later_local)
                VALUES (?, 1)
                ON CONFLICT(work_id) DO NOTHING
                """,
                (work_id,),
            )

            # Rebuild FTS5 row for this work
            conn.execute("DELETE FROM works_fts WHERE work_id = ?", (work_id,))
            summary_plain = " ".join(
                filter(
                    None,
                    [
                        strip_html_to_text(work_data.get("summary_html")),
                        strip_html_to_text(work_data.get("start_notes_html")),
                        strip_html_to_text(work_data.get("end_notes_html")),
                    ],
                )
            )
            conn.execute(
                """
                INSERT INTO works_fts(work_id, title, authors, tags, summary, body_text)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    work_id,
                    work_data.get("title") or "",
                    authors_display,
                    " | ".join(all_tag_strings),
                    summary_plain,
                    "\n".join(chapter_texts),
                ),
            )

            return "updated" if existing else "inserted"

    def import_epub_work(
        self,
        work_data: dict[str, Any],
        *,
        update_if_exists: bool = True,
    ) -> tuple[int, str]:
        """
        Save a parsed non-AO3 EPUB work in the dedicated 900,000,001+ ID range.
        When update_if_exists=True and an imported work with the same title & author exists,
        updates it in place while preserving reading progress and bookmarks.
        """
        imported_base = 900_000_000
        title = (work_data.get("title") or "Imported Book").strip()
        authors = work_data.get("authors") or [
            {"author_name": "Unknown Author", "pseud_name": "Unknown Author"}
        ]
        authors_display = ", ".join(
            (a.get("pseud_name") or a.get("author_name") or "Unknown Author")
            for a in authors
        )

        target_id: int | None = None
        with self.connect() as conn:
            if update_if_exists:
                match = conn.execute(
                    """
                    SELECT work_id FROM works
                    WHERE source_type = 'epub'
                      AND LOWER(title) = LOWER(?)
                      AND LOWER(authors_display) = LOWER(?)
                    ORDER BY work_id ASC LIMIT 1
                    """,
                    (title, authors_display),
                ).fetchone()
                if match:
                    target_id = int(match["work_id"])

            if target_id is None:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(work_id), ?) FROM works WHERE work_id >= ?",
                    (imported_base, imported_base),
                ).fetchone()
                target_id = max(imported_base, int(max_row[0])) + 1

        payload = dict(work_data)
        payload["work_id"] = target_id
        payload["source_type"] = "epub"
        today = utc_now_iso()[:10]
        if not payload.get("updated_at"):
            payload["updated_at"] = payload.get("published_at") or today
        action = self.upsert_work(payload, on_ao3_to_read=False)
        return target_id, action

    def update_imported_work_metadata(
        self,
        work_id: int,
        *,
        title: str,
        author_name: str,
        rating: str,
        fandoms_csv: str,
        freeforms_csv: str,
        summary_text: str,
        is_complete: bool = True,
    ) -> bool:
        """Edit metadata/tags for an imported EPUB work and rebuild its FTS5 search index."""
        existing = self.get_work(int(work_id), include_chapters=True)
        if not existing or existing.get("source_type") == "ao3":
            return False

        clean_title = title.strip() or existing["title"]
        clean_authors = [
            {"author_name": a.strip(), "pseud_name": a.strip()}
            for a in author_name.split(",")
            if a.strip()
        ] or existing["authors"]
        fandoms = [f.strip() for f in fandoms_csv.split(",") if f.strip()] or [
            "Books & Literature (Imported)"
        ]
        freeforms = [t.strip() for t in freeforms_csv.split(",") if t.strip()]
        clean_rating = rating.strip() or existing["rating"] or "Not Rated"

        raw_sum = summary_text.strip()
        if raw_sum and not raw_sum.lstrip().startswith("<"):
            summary_html = "".join(
                f"<p>{html.escape(p.strip())}</p>"
                for p in re.split(r"\n\s*\n", raw_sum)
                if p.strip()
            )
        else:
            summary_html = raw_sum

        updated_payload = {
            "work_id": int(work_id),
            "title": clean_title,
            "authors": clean_authors,
            "rating": clean_rating,
            "tags": {
                "rating": [clean_rating],
                "warning": existing["tags"].get("warning") or ["No Archive Warnings Apply"],
                "category": existing["tags"].get("category") or [],
                "fandom": fandoms,
                "relationship": existing["tags"].get("relationship") or [],
                "character": existing["tags"].get("character") or [],
                "freeform": freeforms,
            },
            "language": existing.get("language") or "English",
            "series": existing.get("series") or [],
            "words": existing["words"],
            "chapters_count": existing["chapters_count"],
            "chapters_expected": existing["chapters_count"] if is_complete else None,
            "is_complete": is_complete,
            "is_restricted": False,
            "published_at": existing.get("published_at") or "",
            "updated_at": existing.get("updated_at") or utc_now_iso()[:10],
            "summary_html": summary_html,
            "start_notes_html": existing.get("start_notes_html") or "",
            "end_notes_html": existing.get("end_notes_html") or "",
            "workskin_css": existing.get("workskin_css") or "",
            "chapters": existing.get("chapters") or [],
            "source_type": existing.get("source_type") or "epub",
            "source_label": existing.get("source_label") or "",
        }
        self.upsert_work(updated_payload, on_ao3_to_read=False)
        return True

    def delete_work(self, work_id: int) -> bool:
        """Permanently delete a work (used for removing an imported EPUB if desired)."""
        wid = int(work_id)
        with self.connect() as conn:
            conn.execute("DELETE FROM works_fts WHERE work_id = ?", (wid,))
            cur = conn.execute("DELETE FROM works WHERE work_id = ?", (wid,))
            return cur.rowcount > 0

    def update_ao3_to_read_membership(
        self,
        active_to_read_ids: set[int],
        visited_texts: dict[int, str] | None = None,
    ) -> None:
        """
        Mark which archived works are currently on AO3's Marked for Later list,
        WITHOUT deleting any works that were removed on AO3.
        """
        with self.connect() as conn:
            conn.execute("UPDATE works SET on_ao3_to_read = 0 WHERE source_type = 'ao3'")
            for wid in active_to_read_ids:
                v_text = (visited_texts or {}).get(wid, "")
                if v_text:
                    conn.execute(
                        "UPDATE works SET on_ao3_to_read = 1, ao3_last_visited_text = ? WHERE work_id = ?",
                        (v_text, wid),
                    )
                else:
                    conn.execute(
                        "UPDATE works SET on_ao3_to_read = 1 WHERE work_id = ?",
                        (wid,),
                    )

    def get_work_sync_digest(self, work_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT work_id, title, chapters_count, chapters_expected, is_complete,
                       updated_at, words, last_synced_at
                FROM works WHERE work_id = ?
                """,
                (work_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_incomplete_work_ids(
        self, limit: int = 50, min_age_hours: int = 0
    ) -> list[int]:
        """Return WIP works ordered by oldest sync check first, respecting cooldown."""
        params: list[Any] = []
        age_clause = ""
        if min_age_hours > 0:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(hours=min_age_hours)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            age_clause = "AND (last_synced_at = '' OR last_synced_at <= ?)"
            params.append(cutoff)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT work_id FROM works
                WHERE is_complete = 0 AND source_type = 'ao3' {age_clause}
                ORDER BY last_synced_at ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [int(r["work_id"]) for r in rows]

    def get_work_chapter_ids(self, work_id: int) -> list[tuple[int, int | None]]:
        """Return ordered [(chapter_number, ao3_chapter_id), ...] for prefix verification."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT chapter_number, ao3_chapter_id
                FROM chapters
                WHERE work_id = ?
                ORDER BY chapter_number ASC
                """,
                (int(work_id),),
            ).fetchall()
            return [
                (int(r["chapter_number"]), int(r["ao3_chapter_id"]) if r["ao3_chapter_id"] else None)
                for r in rows
            ]

    def merge_incremental_work_update(
        self,
        work_id: int,
        latest_meta: dict[str, Any],
        new_chapters: list[dict[str, Any]],
        *,
        on_ao3_to_read: bool | None = None,
        ao3_last_visited_text: str | None = None,
    ) -> str:
        """
        Merge newly downloaded tail chapters onto an existing archived work while preserving
        previous chapters and work-level summary/notes omitted on chapter > 1 pages.
        """
        existing = self.get_work(int(work_id), include_chapters=True)
        if not existing:
            merged = dict(latest_meta, chapters=new_chapters)
            return self.upsert_work(
                merged,
                on_ao3_to_read=on_ao3_to_read,
                ao3_last_visited_text=ao3_last_visited_text,
            )

        new_nums = {int(c["chapter_number"]) for c in new_chapters}
        kept_chapters = [
            c for c in (existing.get("chapters") or []) if int(c["chapter_number"]) not in new_nums
        ]
        all_chapters = sorted(
            [*kept_chapters, *new_chapters],
            key=lambda c: int(c["chapter_number"]),
        )

        merged = dict(latest_meta)
        # Preserve work-level preface fields if single-chapter > 1 page didn't include them
        for field_name in ("summary_html", "start_notes_html", "end_notes_html", "workskin_css"):
            if not merged.get(field_name) and existing.get(field_name):
                merged[field_name] = existing[field_name]
        merged["chapters"] = all_chapters
        merged["chapters_count"] = max(int(merged.get("chapters_count") or 0), len(all_chapters))
        exp = merged.get("chapters_expected")
        if exp is not None and merged["chapters_count"] >= int(exp):
            merged["is_complete"] = True

        return self.upsert_work(
            merged,
            on_ao3_to_read=on_ao3_to_read,
            ao3_last_visited_text=ao3_last_visited_text,
        )

    def touch_work_sync_check(self, work_id: int) -> None:
        """Record that a WIP was checked and confirmed unchanged without rewriting chapters."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE works SET last_synced_at = ? WHERE work_id = ?",
                (utc_now_iso(), int(work_id)),
            )

    # ------------------------------------------------------------------
    # Hydrating Works for Blurbs & Reader Pages
    # ------------------------------------------------------------------
    def _hydrate_work_blurbs(
        self, conn: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> list[dict[str, Any]]:
        if not rows:
            return []
        work_ids = [int(r["work_id"]) for r in rows]
        placeholders = ",".join("?" for _ in work_ids)

        authors_map: dict[int, list[dict[str, str]]] = {wid: [] for wid in work_ids}
        for r in conn.execute(
            f"""
            SELECT work_id, author_name, pseud_name
            FROM work_authors
            WHERE work_id IN ({placeholders})
            ORDER BY position ASC
            """,
            work_ids,
        ):
            authors_map[int(r["work_id"])].append(
                {"author_name": r["author_name"], "pseud_name": r["pseud_name"]}
            )

        tags_map: dict[int, dict[str, list[str]]] = {
            wid: {t: [] for t in TAG_TYPES} for wid in work_ids
        }
        for r in conn.execute(
            f"""
            SELECT wt.work_id, t.name, t.tag_type
            FROM work_tags wt
            JOIN tags t ON t.id = wt.tag_id
            WHERE wt.work_id IN ({placeholders})
            ORDER BY wt.position ASC
            """,
            work_ids,
        ):
            wid = int(r["work_id"])
            t_type = r["tag_type"]
            if t_type in tags_map[wid]:
                tags_map[wid][t_type].append(r["name"])

        series_map: dict[int, list[dict[str, Any]]] = {wid: [] for wid in work_ids}
        for r in conn.execute(
            f"""
            SELECT ws.work_id, ws.series_id, ws.part_number, ws.prev_work_id, ws.next_work_id, s.title
            FROM work_series ws
            JOIN series s ON s.series_id = ws.series_id
            WHERE ws.work_id IN ({placeholders})
            ORDER BY ws.part_number ASC
            """,
            work_ids,
        ):
            series_map[int(r["work_id"])].append(dict(r))

        reading_map: dict[int, dict[str, Any]] = {}
        for r in conn.execute(
            f"SELECT * FROM reading_state WHERE work_id IN ({placeholders})", work_ids
        ):
            reading_map[int(r["work_id"])] = dict(r)

        bookmark_map: dict[int, dict[str, Any]] = {}
        for r in conn.execute(
            f"SELECT * FROM bookmarks WHERE work_id IN ({placeholders})", work_ids
        ):
            b_dict = dict(r)
            b_dict["tags_list"] = [
                t.strip() for t in (b_dict.get("bookmarker_tags") or "").split(",") if t.strip()
            ]
            bookmark_map[int(r["work_id"])] = b_dict

        hydrated: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            wid = int(item["work_id"])
            item["authors"] = authors_map.get(wid) or [
                {"author_name": item["authors_display"], "pseud_name": item["authors_display"]}
            ]
            item["tags"] = tags_map.get(wid) or {t: [] for t in TAG_TYPES}
            item["series"] = series_map.get(wid) or []
            item["reading"] = reading_map.get(wid) or {
                "last_chapter_number": 1,
                "visit_count": 0,
                "last_read_at": "",
                "marked_for_later_local": 1,
                "is_finished_reading": 0,
                "local_kudos": 0,
                "last_scroll_percent": 0.0,
                "last_read_chapters_count": 0,
            }
            item["reading"].setdefault("last_scroll_percent", 0.0)
            item["reading"].setdefault("last_read_chapters_count", 0)
            last_seen_ch = int(item["reading"].get("last_read_chapters_count") or 0)
            item["unread_new_chapters"] = (
                max(0, int(item["chapters_count"]) - last_seen_ch)
                if int(item["reading"].get("visit_count") or 0) > 0 and last_seen_ch > 0
                else 0
            )
            item["reading_minutes"] = max(1, round(int(item.get("words") or 0) / 225))
            item["bookmark"] = bookmark_map.get(wid)
            exp = item["chapters_expected"]
            item["chapters_display"] = f"{item['chapters_count']}/{exp if exp else '?'}"
            hydrated.append(item)
        return hydrated

    def get_work(self, work_id: int, include_chapters: bool = True) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM works WHERE work_id = ?", (work_id,)
            ).fetchone()
            if not row:
                return None
            work = self._hydrate_work_blurbs(conn, [row])[0]
            # Check which prev/next works in series exist locally
            for s in work["series"]:
                for key in ("prev_work_id", "next_work_id"):
                    linked_id = s.get(key)
                    if linked_id:
                        exists = conn.execute(
                            "SELECT title FROM works WHERE work_id = ?", (linked_id,)
                        ).fetchone()
                        s[f"{key}_local"] = dict(exists) if exists else None
            if include_chapters:
                ch_rows = conn.execute(
                    """
                    SELECT * FROM chapters
                    WHERE work_id = ?
                    ORDER BY chapter_number ASC
                    """,
                    (work_id,),
                ).fetchall()
                work["chapters"] = [dict(c) for c in ch_rows]
            return work

    # ------------------------------------------------------------------
    # AO3 Faceted Filtering & Full-Text Search
    # ------------------------------------------------------------------
    def _build_filter_where(
        self, wf: WorkFilter
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = ["1=1"]
        params: list[Any] = []

        if wf.query.strip():
            fts_q = _sanitize_fts_query(wf.query)
            if fts_q:
                clauses.append(
                    "w.work_id IN (SELECT work_id FROM works_fts WHERE works_fts MATCH ?)"
                )
                params.append(fts_q)

        if wf.title.strip():
            clauses.append("LOWER(w.title) LIKE ?")
            params.append(f"%{wf.title.strip().lower()}%")

        if wf.author.strip():
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM work_authors wa
                    WHERE wa.work_id = w.work_id
                      AND (LOWER(wa.author_name) LIKE ? OR LOWER(wa.pseud_name) LIKE ?)
                )
                """
            )
            q_auth = f"%{wf.author.strip().lower()}%"
            params.extend([q_auth, q_auth])

        if wf.tag_name.strip():
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM work_tags wt
                    JOIN tags t ON t.id = wt.tag_id
                    WHERE wt.work_id = w.work_id AND LOWER(t.name) = LOWER(?)
                )
                """
            )
            params.append(wf.tag_name.strip())

        if wf.series_id is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM work_series ws WHERE ws.work_id = w.work_id AND ws.series_id = ?)"
            )
            params.append(int(wf.series_id))

        if wf.only_bookmarked:
            clauses.append(
                "EXISTS (SELECT 1 FROM bookmarks b WHERE b.work_id = w.work_id)"
            )
        if wf.only_recs:
            clauses.append(
                "EXISTS (SELECT 1 FROM bookmarks b WHERE b.work_id = w.work_id AND b.is_rec = 1)"
            )
        if wf.only_to_read_local:
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM reading_state rs
                    WHERE rs.work_id = w.work_id AND rs.marked_for_later_local = 1
                )
                """
            )
        if wf.only_on_ao3_to_read:
            clauses.append("w.on_ao3_to_read = 1")
        if wf.only_history:
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM reading_state rs
                    WHERE rs.work_id = w.work_id AND rs.visit_count > 0
                )
                """
            )

        if wf.source_type == "ao3":
            clauses.append("w.source_type = 'ao3'")
        elif wf.source_type == "epub":
            clauses.append("w.source_type = 'epub'")

        if wf.complete == "T":
            clauses.append("w.is_complete = 1")
        elif wf.complete == "F":
            clauses.append("w.is_complete = 0")

        if wf.crossover == "T":
            clauses.append(
                """
                (SELECT COUNT(*) FROM work_tags wt
                 JOIN tags t ON t.id = wt.tag_id
                 WHERE wt.work_id = w.work_id AND t.tag_type = 'fandom') > 1
                """
            )
        elif wf.crossover == "F":
            clauses.append(
                """
                (SELECT COUNT(*) FROM work_tags wt
                 JOIN tags t ON t.id = wt.tag_id
                 WHERE wt.work_id = w.work_id AND t.tag_type = 'fandom') <= 1
                """
            )

        if wf.words_from is not None:
            clauses.append("w.words >= ?")
            params.append(int(wf.words_from))
        if wf.words_to is not None:
            clauses.append("w.words <= ?")
            params.append(int(wf.words_to))

        if wf.date_from.strip():
            clauses.append("COALESCE(NULLIF(w.updated_at, ''), w.published_at) >= ?")
            params.append(wf.date_from.strip())
        if wf.date_to.strip():
            clauses.append("COALESCE(NULLIF(w.updated_at, ''), w.published_at) <= ?")
            params.append(wf.date_to.strip())

        if wf.language.strip():
            clauses.append("LOWER(w.language) = LOWER(?)")
            params.append(wf.language.strip())

        # Include tags (AO3 uses AND semantics across checked include tags!)
        for t_type, names in (wf.include_tags or {}).items():
            for name in names:
                clean_name = name.strip()
                if not clean_name:
                    continue
                clauses.append(
                    """
                    EXISTS (
                        SELECT 1 FROM work_tags wt
                        JOIN tags t ON t.id = wt.tag_id
                        WHERE wt.work_id = w.work_id AND t.tag_type = ? AND t.name = ?
                    )
                    """
                )
                params.extend([t_type, clean_name])

        # Exclude tags (NOT EXISTS for any excluded tag)
        for t_type, names in (wf.exclude_tags or {}).items():
            for name in names:
                clean_name = name.strip()
                if not clean_name:
                    continue
                clauses.append(
                    """
                    NOT EXISTS (
                        SELECT 1 FROM work_tags wt
                        JOIN tags t ON t.id = wt.tag_id
                        WHERE wt.work_id = w.work_id AND t.tag_type = ? AND t.name = ?
                    )
                    """
                )
                params.extend([t_type, clean_name])

        # Free-entry "Other tags to include" / "Other tags to exclude"
        for other_inc in wf.other_tag_names or []:
            clean_name = other_inc.strip()
            if not clean_name:
                continue
            clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM work_tags wt
                    JOIN tags t ON t.id = wt.tag_id
                    WHERE wt.work_id = w.work_id AND LOWER(t.name) LIKE ?
                )
                """
            )
            params.append(f"%{clean_name.lower()}%")

        for other_exc in wf.excluded_tag_names or []:
            clean_name = other_exc.strip()
            if not clean_name:
                continue
            clauses.append(
                """
                NOT EXISTS (
                    SELECT 1 FROM work_tags wt
                    JOIN tags t ON t.id = wt.tag_id
                    WHERE wt.work_id = w.work_id AND LOWER(t.name) LIKE ?
                )
                """
            )
            params.append(f"%{clean_name.lower()}%")

        return clauses, params

    def search_works(self, wf: WorkFilter) -> dict[str, Any]:
        """
        Execute an AO3 filtered works query and compute live faceted tag counts
        for the right-hand Filter sidebar.
        """
        clauses, params = self._build_filter_where(wf)
        where_sql = " AND ".join(clauses)

        if wf.only_history and wf.sort_column == "revised_at":
            order_sql = (
                "(SELECT rs.last_read_at FROM reading_state rs WHERE rs.work_id = w.work_id) DESC, w.work_id DESC"
            )
        elif wf.series_id is not None and wf.sort_column == "revised_at":
            order_sql = (
                "(SELECT ws.part_number FROM work_series ws WHERE ws.work_id = w.work_id AND ws.series_id = "
                f"{int(wf.series_id)}) ASC, w.work_id ASC"
            )
        else:
            order_sql = SORT_COLUMNS.get(wf.sort_column, SORT_COLUMNS["revised_at"])

        page = max(1, int(wf.page or 1))
        per_page = max(1, min(100, int(wf.per_page or 20)))
        offset = (page - 1) * per_page

        with self.connect() as conn:
            total_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM works w WHERE {where_sql}", params
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT w.*
                FROM works w
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()

            works = self._hydrate_work_blurbs(conn, rows)

            # Compute AO3 sidebar facets (top 15 tags per category within the current filtered set)
            facets: dict[str, list[dict[str, Any]]] = {t: [] for t in TAG_TYPES}
            facet_rows = conn.execute(
                f"""
                SELECT t.tag_type, t.name, COUNT(DISTINCT wt.work_id) AS cnt
                FROM work_tags wt
                JOIN tags t ON t.id = wt.tag_id
                JOIN works w ON w.work_id = wt.work_id
                WHERE {where_sql}
                GROUP BY t.tag_type, t.name
                ORDER BY cnt DESC, LOWER(t.name) ASC
                """,
                params,
            ).fetchall()

            for fr in facet_rows:
                t_type = fr["tag_type"]
                if t_type in facets and len(facets[t_type]) < 15:
                    facets[t_type].append({"name": fr["name"], "count": int(fr["cnt"])})

            languages = [
                r["language"]
                for r in conn.execute(
                    "SELECT DISTINCT language FROM works WHERE language != '' ORDER BY language ASC"
                ).fetchall()
            ]

        total_pages = max(1, (total_count + per_page - 1) // per_page)
        return {
            "works": works,
            "total": total_count,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "facets": facets,
            "languages": languages,
        }

    # ------------------------------------------------------------------
    # Fandoms, Series, Authors, Reading Progress, and Bookmarks
    # ------------------------------------------------------------------
    def get_fandoms_directory(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.name, COUNT(DISTINCT wt.work_id) AS count
                FROM tags t
                JOIN work_tags wt ON wt.tag_id = t.id
                WHERE t.tag_type = 'fandom'
                GROUP BY t.id
                ORDER BY LOWER(t.name) ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_top_fandoms(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.name, COUNT(DISTINCT wt.work_id) AS count
                FROM tags t
                JOIN work_tags wt ON wt.tag_id = t.id
                WHERE t.tag_type = 'fandom'
                GROUP BY t.id
                ORDER BY count DESC, LOWER(t.name) ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_series(self, series_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            s_row = conn.execute(
                "SELECT * FROM series WHERE series_id = ?", (series_id,)
            ).fetchone()
            if not s_row:
                return None
            result = self.search_works(WorkFilter(series_id=series_id, per_page=100))
            total_words = sum(int(w["words"]) for w in result["works"])
            return {
                "series_id": int(s_row["series_id"]),
                "title": s_row["title"],
                "works": result["works"],
                "works_count": len(result["works"]),
                "total_words": total_words,
            }

    def get_archive_stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            works_count = int(
                conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
            )
            words_total = int(
                conn.execute("SELECT COALESCE(SUM(words), 0) FROM works").fetchone()[0]
            )
            fandoms_count = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT wt.tag_id) FROM work_tags wt JOIN tags t ON t.id = wt.tag_id WHERE t.tag_type = 'fandom'"
                ).fetchone()[0]
            )
            authors_count = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT author_name) FROM work_authors"
                ).fetchone()[0]
            )
            to_read_local = int(
                conn.execute(
                    "SELECT COUNT(*) FROM reading_state WHERE marked_for_later_local = 1"
                ).fetchone()[0]
            )
            bookmarks_count = int(
                conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
            )
            wips_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM works WHERE is_complete = 0 AND source_type = 'ao3'"
                ).fetchone()[0]
            )
            imported_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM works WHERE source_type != 'ao3'"
                ).fetchone()[0]
            )
            last_sync = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return {
                "works_count": works_count,
                "words_total": words_total,
                "fandoms_count": fandoms_count,
                "authors_count": authors_count,
                "to_read_local": to_read_local,
                "bookmarks_count": bookmarks_count,
                "wips_count": wips_count,
                "imported_count": imported_count,
                "last_sync": dict(last_sync) if last_sync else None,
            }

    def get_updated_unread_works(self, limit: int = 6) -> list[dict[str, Any]]:
        """Return previously started works that received new chapters since the user's last visit."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT w.*
                FROM works w
                JOIN reading_state rs ON rs.work_id = w.work_id
                WHERE rs.visit_count > 0
                  AND rs.last_read_chapters_count > 0
                  AND w.chapters_count > rs.last_read_chapters_count
                ORDER BY w.last_synced_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return self._hydrate_work_blurbs(conn, rows)

    def get_continue_reading(self, limit: int = 5) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT w.*
                FROM works w
                JOIN reading_state rs ON rs.work_id = w.work_id
                WHERE rs.visit_count > 0 AND rs.is_finished_reading = 0
                ORDER BY rs.last_read_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return self._hydrate_work_blurbs(conn, rows)

    def record_reading_visit(
        self,
        work_id: int,
        chapter_number: int = 1,
        ao3_chapter_id: int | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            w_row = conn.execute(
                "SELECT chapters_count FROM works WHERE work_id = ?", (int(work_id),)
            ).fetchone()
            curr_total_ch = int(w_row["chapters_count"]) if w_row else int(chapter_number)
            conn.execute(
                """
                INSERT INTO reading_state (
                    work_id, last_chapter_number, last_ao3_chapter_id,
                    visit_count, last_read_at, marked_for_later_local,
                    last_scroll_percent, last_read_chapters_count
                ) VALUES (?, ?, ?, 1, ?, 1, 0.0, ?)
                ON CONFLICT(work_id) DO UPDATE SET
                    last_scroll_percent = CASE
                        WHEN reading_state.last_chapter_number = excluded.last_chapter_number
                        THEN reading_state.last_scroll_percent
                        ELSE 0.0
                    END,
                    last_chapter_number = excluded.last_chapter_number,
                    last_ao3_chapter_id = COALESCE(excluded.last_ao3_chapter_id, reading_state.last_ao3_chapter_id),
                    visit_count = reading_state.visit_count + 1,
                    last_read_at = excluded.last_read_at,
                    last_read_chapters_count = MAX(reading_state.last_read_chapters_count, excluded.last_read_chapters_count)
                """,
                (int(work_id), int(chapter_number), ao3_chapter_id, now, curr_total_ch),
            )

    def update_scroll_progress(
        self, work_id: int, chapter_number: int, scroll_percent: float
    ) -> None:
        """Persist exact mid-chapter scroll percentage (0..100) for an actively visited work."""
        pct = max(0.0, min(100.0, float(scroll_percent)))
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE reading_state
                SET last_chapter_number = ?,
                    last_scroll_percent = ?,
                    last_read_at = ?
                WHERE work_id = ? AND visit_count > 0
                """,
                (int(chapter_number), round(pct, 1), now, int(work_id)),
            )

    def reset_work_reading_data(self, work_id: int) -> None:
        """
        Remove a work from reading history and reset all local user state
        (chapter & scroll progress, read/later status, unread WIP baseline,
        local kudos, bookmarks, and AO3 visited note) without deleting the
        archived work or its chapters from the server.
        """
        wid = int(work_id)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO reading_state (
                    work_id, last_chapter_number, last_ao3_chapter_id,
                    visit_count, last_read_at, marked_for_later_local,
                    is_finished_reading, local_kudos, last_scroll_percent,
                    last_read_chapters_count
                ) VALUES (?, 1, NULL, 0, '', 1, 0, 0, 0.0, 0)
                ON CONFLICT(work_id) DO UPDATE SET
                    last_chapter_number = 1,
                    last_ao3_chapter_id = NULL,
                    visit_count = 0,
                    last_read_at = '',
                    marked_for_later_local = 1,
                    is_finished_reading = 0,
                    local_kudos = 0,
                    last_scroll_percent = 0.0,
                    last_read_chapters_count = 0
                """,
                (wid,),
            )
            conn.execute("DELETE FROM bookmarks WHERE work_id = ?", (wid,))
            conn.execute(
                "UPDATE works SET ao3_last_visited_text = '' WHERE work_id = ?",
                (wid,),
            )

    def export_online_backup_bytes(self) -> bytes:
        """Create a consistent single-file SQLite snapshot using sqlite3's online backup API."""
        with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            src = sqlite3.connect(str(self.db_path), timeout=30.0)
            dst = sqlite3.connect(str(tmp_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            return tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)

    def toggle_marked_for_later_local(
        self, work_id: int, mark_for_later: bool
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO reading_state(work_id, marked_for_later_local, is_finished_reading)
                VALUES (?, ?, ?)
                ON CONFLICT(work_id) DO UPDATE SET
                    marked_for_later_local = excluded.marked_for_later_local,
                    is_finished_reading = excluded.is_finished_reading
                """,
                (work_id, int(mark_for_later), int(not mark_for_later)),
            )

    def give_local_kudos(self, work_id: int) -> bool:
        """Give local kudos to a work (returns True if newly added)."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT local_kudos FROM reading_state WHERE work_id = ?", (work_id,)
            ).fetchone()
            if row and int(row["local_kudos"]) >= 1:
                return False
            conn.execute(
                """
                INSERT INTO reading_state(work_id, local_kudos) VALUES (?, 1)
                ON CONFLICT(work_id) DO UPDATE SET local_kudos = 1
                """,
                (work_id,),
            )
            return True

    def save_bookmark(
        self,
        work_id: int,
        notes: str = "",
        bookmarker_tags: str = "",
        is_rec: bool = False,
    ) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO bookmarks(work_id, notes, bookmarker_tags, is_rec, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(work_id) DO UPDATE SET
                    notes = excluded.notes,
                    bookmarker_tags = excluded.bookmarker_tags,
                    is_rec = excluded.is_rec,
                    updated_at = excluded.updated_at
                """,
                (work_id, notes.strip(), bookmarker_tags.strip(), int(is_rec), now, now),
            )

    def delete_bookmark(self, work_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM bookmarks WHERE work_id = ?", (work_id,))
