"""lxml-based parser for AO3 login, Marked for Later listings, and full work HTML pages."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import unquote

from lxml import etree, html as lxml_html

from ao3_archive.db import strip_html_to_text

_INT_RE = re.compile(r"\d+")
_WORK_ID_RE = re.compile(r"/works/(\d+)")
_CHAPTER_ID_RE = re.compile(r"/chapters/(\d+)")
_SERIES_ID_RE = re.compile(r"/series/(\d+)")
_PART_NUM_RE = re.compile(r"Part\s+(\d+)\s+of", re.IGNORECASE)
_PSEUD_HREF_RE = re.compile(r"/users/([^/?#]+)(?:/pseuds/([^/?#]+))?")
_CHAPTER_PREFIX_RE = re.compile(r"^Chapter\s+\d+\s*:?\s*", re.IGNORECASE)


@dataclass
class MarkedWorkStub:
    work_id: int
    title: str = ""
    updated_date: str = ""  # YYYY-MM-DD if parseable
    chapters_count: int = 1
    chapters_expected: int | None = None
    words: int = 0
    last_visited_text: str = ""
    is_deleted: bool = False


@dataclass
class ChapterIndexEntry:
    chapter_number: int
    ao3_chapter_id: int | None
    title: str = ""
    published_at: str = ""


def parse_ao3_int(text: str | None, default: int = 0) -> int:
    if not text:
        return default
    cleaned = text.replace(",", "").strip()
    m = _INT_RE.search(cleaned)
    return int(m.group(0)) if m else default


def parse_ao3_date(raw_date: str | None) -> str:
    """Normalize AO3 dates like '13 Dec 2026' or '2026-12-13' into 'YYYY-MM-DD'."""
    if not raw_date:
        return ""
    s = " ".join(raw_date.strip().split())
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def parse_chapters_tuple(raw: str | None) -> tuple[int, int | None, bool]:
    """Parse '3/10', '5/5', or '4/?' into (count, expected_or_None, is_complete)."""
    if not raw or "/" not in raw:
        val = parse_ao3_int(raw, 1)
        return max(1, val), max(1, val), True
    left, _, right = raw.strip().partition("/")
    count = max(1, parse_ao3_int(left, 1))
    right_clean = right.strip().replace(",", "")
    if right_clean in ("?", "") or not right_clean.isdigit():
        return count, None, False
    expected = int(right_clean)
    return count, expected, count >= expected


def _parse_doc(html_text: str) -> lxml_html.HtmlElement:
    if not html_text or not html_text.strip():
        return lxml_html.fromstring("<html><body></body></html>")
    return lxml_html.fromstring(html_text)


def _sanitize_fragment(el: lxml_html.HtmlElement | None) -> str:
    """Serialize inner HTML of an AO3 userstuff container safely without landmark headings or scripts."""
    if el is None:
        return ""
    node = copy.deepcopy(el)
    # Remove script/iframe/object/style tags and AO3 screenreader landmark headings ("Chapter Text", "Work Text:")
    for bad in node.xpath(
        ".//script | .//iframe | .//object | .//embed | .//*[contains(concat(' ', normalize-space(@class), ' '), ' landmark ')]"
    ):
        parent = bad.getparent()
        if parent is not None:
            # Preserve tail text if any
            if bad.tail:
                prev = bad.getprevious()
                if prev is not None:
                    prev.tail = (prev.tail or "") + bad.tail
                else:
                    parent.text = (parent.text or "") + bad.tail
            parent.remove(bad)

    # Strip inline event handlers (onclick, onload, etc.)
    for child in node.iter():
        if isinstance(child.tag, str):
            for attr in list(child.attrib.keys()):
                if attr.lower().startswith("on"):
                    del child.attrib[attr]

    parts: list[str] = []
    if node.text:
        parts.append(
            node.text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
    for child in node:
        parts.append(
            etree.tostring(child, encoding="unicode", method="html")
        )
    out_html = "".join(parts).strip()
    out_html = re.sub(r"(?:\u00a0|&nbsp;){3,}", " ", out_html, flags=re.IGNORECASE)
    return out_html


def sanitize_workskin_css(raw_css: str) -> str:
    """Sanitize AO3 #workskin CSS to prevent </style> breakout or external @import calls."""
    if not raw_css:
        return ""
    css = re.sub(r"</\s*style[^>]*>", "", raw_css, flags=re.IGNORECASE)
    css = re.sub(r"@import[^;]+;?", "", css, flags=re.IGNORECASE)
    return css.strip()


def extract_authenticity_token(html_text: str) -> str | None:
    doc = _parse_doc(html_text)
    # Prefer the login form's authenticity_token if present
    tokens = doc.xpath(
        "//form[contains(@action, '/users/login')]//input[@name='authenticity_token']/@value"
    )
    if not tokens:
        tokens = doc.xpath("//input[@name='authenticity_token']/@value")
    if not tokens:
        tokens = doc.xpath("//meta[@name='csrf-token']/@content")
    return tokens[0].strip() if tokens else None


def is_logged_in_html(html_text: str) -> bool:
    if not html_text:
        return False
    doc = _parse_doc(html_text)
    logout_links = doc.xpath(
        "//a[contains(@href, '/users/logout')] | //div[@id='greeting']//a[contains(text(), 'Log Out')]"
    )
    return len(logout_links) > 0


_NAV_NUM_PREFIX_RE = re.compile(r"^\d+\.\s*")


def parse_chapter_index_entries(html_text: str) -> list[ChapterIndexEntry]:
    """
    Parse AO3's /works/<id>/navigate Chapter Index page into ordered ChapterIndexEntry items.
    Extracts each chapter's number, ao3_chapter_id, title, and YYYY-MM-DD publish date.
    """
    doc = _parse_doc(html_text)
    items = doc.xpath("//ol[contains(@class, 'chapter') and contains(@class, 'index')]/li")
    entries: list[ChapterIndexEntry] = []
    for idx, li in enumerate(items, start=1):
        ao3_cid: int | None = None
        title = ""
        links = li.xpath(".//a[contains(@href, '/chapters/')]")
        if links:
            href = links[0].get("href") or ""
            cm = _CHAPTER_ID_RE.search(href)
            if cm:
                ao3_cid = int(cm.group(1))
            raw_t = " ".join(" ".join(links[0].itertext()).split())
            raw_t = _NAV_NUM_PREFIX_RE.sub("", raw_t).strip()
            title = _CHAPTER_PREFIX_RE.sub("", raw_t).strip()

        pub_date = ""
        dt_nodes = li.xpath(".//span[contains(@class, 'datetime')]/text()")
        for raw in dt_nodes:
            iso = parse_ao3_date(raw.strip().strip("()"))
            if iso:
                pub_date = iso
                break

        entries.append(
            ChapterIndexEntry(
                chapter_number=idx,
                ao3_chapter_id=ao3_cid,
                title=title,
                published_at=pub_date,
            )
        )
    return entries


def parse_chapter_index_html(html_text: str) -> tuple[int, str]:
    """
    Parse AO3's lightweight /works/<id>/navigate Chapter Index page.
    Returns (chapter_count, latest_chapter_iso_date) so WIP checks can avoid
    downloading multi-megabyte ?view_full_work=true pages when nothing changed.
    """
    entries = parse_chapter_index_entries(html_text)
    if not entries:
        return 0, ""
    dates = [e.published_at for e in entries if e.published_at]
    latest_date = max(dates) if dates else ""
    return len(entries), latest_date


def parse_marked_for_later_page(
    html_text: str,
) -> tuple[list[MarkedWorkStub], bool, int]:
    """
    Parse one page of /users/<username>/readings?show=to-read.
    Returns (stubs, has_next_page, total_pages).
    """
    doc = _parse_doc(html_text)
    blurbs = doc.xpath(
        "//ol[contains(@class, 'reading') and contains(@class, 'index')]/li[contains(@class, 'blurb')]"
        " | //li[contains(@class, 'reading') and contains(@class, 'blurb')]"
        " | //ol[contains(@class, 'work') and contains(@class, 'index')]/li[contains(@class, 'blurb')]"
        " | //ul[contains(@class, 'series') and contains(@class, 'index')]/li[contains(@class, 'blurb')]"
    )

    seen_ids: set[int] = set()
    stubs: list[MarkedWorkStub] = []

    for li in blurbs:
        classes = li.get("class") or ""
        li_text = " ".join(li.itertext())
        if "deleted" in classes.split() or "has been deleted, sorry" in li_text.lower():
            stubs.append(MarkedWorkStub(work_id=0, is_deleted=True))
            continue

        work_links = li.xpath(
            ".//h4[contains(@class, 'heading')]/a[starts-with(@href, '/works/')]"
        )
        if not work_links:
            # Mystery / unrevealed work or external bookmark
            continue

        href = work_links[0].get("href") or ""
        m = _WORK_ID_RE.search(href)
        if not m:
            continue
        work_id = int(m.group(1))
        if work_id in seen_ids:
            continue
        seen_ids.add(work_id)

        title = " ".join(work_links[0].itertext()).strip()
        dt_nodes = li.xpath(".//div[contains(@class, 'header')]//p[contains(@class, 'datetime')]")
        updated_date = parse_ao3_date(
            " ".join(dt_nodes[0].itertext()) if dt_nodes else ""
        )

        ch_nodes = li.xpath(".//dl[contains(@class, 'stats')]//dd[contains(@class, 'chapters')]")
        ch_raw = " ".join(ch_nodes[0].itertext()).strip() if ch_nodes else "1/1"
        ch_count, ch_expected, _ = parse_chapters_tuple(ch_raw)

        words_nodes = li.xpath(".//dl[contains(@class, 'stats')]//dd[contains(@class, 'words')]")
        words = parse_ao3_int(" ".join(words_nodes[0].itertext()) if words_nodes else "0")

        viewed_nodes = li.xpath(".//h4[contains(@class, 'viewed')]")
        visited_text = ""
        if viewed_nodes:
            raw_viewed = " ".join(" ".join(viewed_nodes[0].itertext()).split())
            # Strip trailing action button texts like "Delete from History" / "Mark as Read"
            raw_viewed = re.sub(r"\s*(Delete from History|Mark as Read).*$", "", raw_viewed).strip()
            visited_text = raw_viewed

        stubs.append(
            MarkedWorkStub(
                work_id=work_id,
                title=title,
                updated_date=updated_date,
                chapters_count=ch_count,
                chapters_expected=ch_expected,
                words=words,
                last_visited_text=visited_text,
                is_deleted=False,
            )
        )

    next_links = doc.xpath(
        "//ol[contains(@class, 'pagination')]//li[contains(@class, 'next')]//a[@href]"
    )
    has_next = len(next_links) > 0

    page_nums = [
        int(txt.strip())
        for txt in doc.xpath("//ol[contains(@class, 'pagination')]//li/a/text() | //ol[contains(@class, 'pagination')]//li/span[contains(@class, 'current')]/text()")
        if txt.strip().isdigit()
    ]
    total_pages = max(page_nums) if page_nums else 1
    return stubs, has_next, total_pages


parse_series_page = parse_marked_for_later_page


def parse_work_html(html_text: str, work_id: int) -> dict[str, Any]:
    """
    Parse an AO3 full work HTML page (/works/<id>?view_full_work=true&view_adult=true).
    Handles both single-chapter and multi-chapter works, restricted works, series, and workskins.
    """
    doc = _parse_doc(html_text)

    # Detect AO3 error / locked / adult-interstitial / retry-later states
    title_nodes = doc.xpath(
        "//div[@id='workskin']//h2[contains(@class, 'title') and contains(@class, 'heading')]"
        " | //div[@id='preface']//h1"
    )
    if not title_nodes:
        page_text = " ".join(doc.itertext())
        if "This work could have adult content" in page_text:
            raise ValueError(f"Work {work_id} hit adult content consent page (view_adult missing).")
        if "registered users of the Archive" in page_text or "Session expired" in page_text:
            raise PermissionError(
                f"Work {work_id} is restricted to logged-in AO3 users and current session is not authenticated."
            )
        raise ValueError(f"Could not locate AO3 work content on page for work {work_id}.")

    title_el = title_nodes[0]
    is_restricted = bool(
        title_el.xpath(".//img[contains(@title, 'Restricted') or contains(@alt, 'Restricted')]")
    )
    title = " ".join(title_el.itertext()).strip()

    # Authors
    authors: list[dict[str, str]] = []
    author_links = doc.xpath(
        "//div[@id='workskin']//h3[contains(@class, 'byline')]//a[@rel='author']"
        " | //div[@id='preface']//div[@class='byline']//a[@rel='author']"
    )
    for a_el in author_links:
        display = " ".join(a_el.itertext()).strip()
        href = a_el.get("href") or ""
        m = _PSEUD_HREF_RE.search(href)
        if m:
            acc = unquote(m.group(1))
            pseud = unquote(m.group(2)) if m.group(2) else display or acc
            authors.append({"author_name": acc, "pseud_name": pseud})
        elif display:
            authors.append({"author_name": display, "pseud_name": display})

    if not authors:
        byline_nodes = doc.xpath("//div[@id='workskin']//h3[contains(@class, 'byline')]")
        raw_byline = " ".join(byline_nodes[0].itertext()).strip() if byline_nodes else "Anonymous"
        raw_byline = re.sub(r"^by\s+", "", raw_byline, flags=re.IGNORECASE).strip() or "Anonymous"
        authors = [{"author_name": raw_byline, "pseud_name": raw_byline}]

    # Metadata tags from dl.work.meta.group
    def _extract_meta_tags(dd_class: str) -> list[str]:
        nodes = doc.xpath(
            f"//dl[contains(@class, 'work') and contains(@class, 'meta')]//dd[contains(concat(' ', normalize-space(@class), ' '), ' {dd_class} ')]//a[contains(@class, 'tag')]"
        )
        result: list[str] = []
        for n in nodes:
            t = " ".join(n.itertext()).strip()
            if t and t not in result:
                result.append(t)
        return result

    tags = {
        "rating": _extract_meta_tags("rating") or ["Not Rated"],
        "warning": _extract_meta_tags("warning") or ["No Archive Warnings Apply"],
        "category": _extract_meta_tags("category"),
        "fandom": _extract_meta_tags("fandom"),
        "relationship": _extract_meta_tags("relationship"),
        "character": _extract_meta_tags("character"),
        "freeform": _extract_meta_tags("freeform"),
    }

    lang_nodes = doc.xpath(
        "//dl[contains(@class, 'work') and contains(@class, 'meta')]//dd[contains(@class, 'language')]"
    )
    language = " ".join(lang_nodes[0].itertext()).strip() if lang_nodes else "English"

    # Series
    series_list: list[dict[str, Any]] = []
    series_spans = doc.xpath(
        "//dl[contains(@class, 'work') and contains(@class, 'meta')]//dd[contains(@class, 'series')]//span[contains(@class, 'series')]"
    )
    for sp in series_spans:
        s_links = sp.xpath(".//a[contains(@href, '/series/')]")
        if not s_links:
            continue
        s_href = s_links[0].get("href") or ""
        sm = _SERIES_ID_RE.search(s_href)
        if not sm:
            continue
        series_id = int(sm.group(1))
        series_title = " ".join(s_links[0].itertext()).strip()
        sp_text = " ".join(sp.itertext())
        pm = _PART_NUM_RE.search(sp_text)
        part_number = int(pm.group(1)) if pm else 1

        prev_links = sp.xpath(".//a[contains(@class, 'previous') and contains(@href, '/works/')]")
        next_links = sp.xpath(".//a[contains(@class, 'next') and contains(@href, '/works/')]")
        prev_id = None
        next_id = None
        if prev_links:
            pwm = _WORK_ID_RE.search(prev_links[0].get("href") or "")
            prev_id = int(pwm.group(1)) if pwm else None
        if next_links:
            nwm = _WORK_ID_RE.search(next_links[0].get("href") or "")
            next_id = int(nwm.group(1)) if nwm else None

        series_list.append(
            {
                "series_id": series_id,
                "title": series_title,
                "part_number": part_number,
                "prev_work_id": prev_id,
                "next_work_id": next_id,
            }
        )

    # Stats block
    def _stat_text(cls_name: str) -> str:
        nodes = doc.xpath(
            f"//dl[contains(@class, 'work') and contains(@class, 'meta')]//dl[contains(@class, 'stats')]//dd[contains(@class, '{cls_name}')]"
        )
        return " ".join(nodes[0].itertext()).strip() if nodes else ""

    published_at = parse_ao3_date(_stat_text("published"))
    updated_at = parse_ao3_date(_stat_text("status")) or published_at
    words = parse_ao3_int(_stat_text("words"), 0)
    chapters_count, chapters_expected, is_complete = parse_chapters_tuple(
        _stat_text("chapters") or "1/1"
    )
    ao3_comments = parse_ao3_int(_stat_text("comments"), 0)
    ao3_kudos = parse_ao3_int(_stat_text("kudos"), 0)
    ao3_bookmarks = parse_ao3_int(_stat_text("bookmarks"), 0)
    ao3_hits = parse_ao3_int(_stat_text("hits"), 0)

    # Custom author workskin CSS (#workskin ...)
    style_blocks = doc.xpath("//div[@id='main']//style/text() | //style[contains(text(), '#workskin')]/text()")
    workskin_css = sanitize_workskin_css("\n".join(style_blocks))

    # Work-level Preface (Summary & Beginning Notes) and Afterword (End Notes)
    work_summary_nodes = doc.xpath(
        "//div[@id='workskin']/div[contains(@class, 'preface')]//div[contains(@class, 'summary')]//blockquote[contains(@class, 'userstuff')]"
    )
    summary_html = _sanitize_fragment(work_summary_nodes[0]) if work_summary_nodes else ""

    work_start_notes_nodes = doc.xpath(
        "//div[@id='workskin']/div[contains(@class, 'preface')]//div[contains(@class, 'notes') and not(contains(@class, 'end'))]//blockquote[contains(@class, 'userstuff')]"
    )
    start_notes_html = (
        _sanitize_fragment(work_start_notes_nodes[0]) if work_start_notes_nodes else ""
    )

    work_end_notes_nodes = doc.xpath(
        "//div[@id='workskin']/div[contains(@class, 'afterword')]//div[@id='work_endnotes' or contains(@class, 'end')]//blockquote[contains(@class, 'userstuff')]"
    )
    end_notes_html = (
        _sanitize_fragment(work_end_notes_nodes[0]) if work_end_notes_nodes else ""
    )

    # Chapters (Multi-chapter vs Single-chapter)
    chapters: list[dict[str, Any]] = []
    chapter_divs = doc.xpath(
        "//div[@id='chapters']/div[contains(concat(' ', normalize-space(@class), ' '), ' chapter ')]"
    )

    if chapter_divs:
        for idx, ch_div in enumerate(chapter_divs, start=1):
            ch_id_attr = ch_div.get("id") or ""
            ch_num = parse_ao3_int(ch_id_attr, idx) if ch_id_attr.startswith("chapter-") else idx

            ao3_chapter_id = None
            ch_title = ""
            h3_nodes = ch_div.xpath(
                ".//div[contains(@class, 'chapter') and contains(@class, 'preface')]//h3[contains(@class, 'title')]"
            )
            if h3_nodes:
                ch_links = h3_nodes[0].xpath(".//a[contains(@href, '/chapters/')]")
                if ch_links:
                    cm = _CHAPTER_ID_RE.search(ch_links[0].get("href") or "")
                    if cm:
                        ao3_chapter_id = int(cm.group(1))
                raw_h3 = " ".join(" ".join(h3_nodes[0].itertext()).split())
                ch_title = _CHAPTER_PREFIX_RE.sub("", raw_h3).strip()

            ch_sum_nodes = ch_div.xpath(
                ".//div[contains(@class, 'summary')]//blockquote[contains(@class, 'userstuff')]"
            )
            ch_summary_html = _sanitize_fragment(ch_sum_nodes[0]) if ch_sum_nodes else ""

            ch_notes_nodes = ch_div.xpath(
                ".//div[@id='notes' or (contains(@class, 'notes') and not(contains(@class, 'end')))]//blockquote[contains(@class, 'userstuff')]"
            )
            ch_start_notes = _sanitize_fragment(ch_notes_nodes[0]) if ch_notes_nodes else ""

            ch_end_nodes = ch_div.xpath(
                ".//div[contains(@class, 'end') and contains(@class, 'notes')]//blockquote[contains(@class, 'userstuff')]"
            )
            ch_end_notes = _sanitize_fragment(ch_end_nodes[0]) if ch_end_nodes else ""

            body_nodes = ch_div.xpath(
                "./div[contains(@class, 'userstuff') and contains(@class, 'module')]"
                " | ./div[contains(@class, 'userstuff')]"
            )
            content_html = _sanitize_fragment(body_nodes[0]) if body_nodes else ""
            ch_words = len(strip_html_to_text(content_html).split())

            chapters.append(
                {
                    "chapter_number": ch_num,
                    "ao3_chapter_id": ao3_chapter_id,
                    "title": ch_title,
                    "published_at": published_at if idx == 1 else "",
                    "summary_html": ch_summary_html,
                    "start_notes_html": ch_start_notes,
                    "end_notes_html": ch_end_notes,
                    "content_html": content_html,
                    "words": ch_words,
                }
            )
    else:
        # Single-chapter work: #chapters directly holds div.userstuff
        single_nodes = doc.xpath(
            "//div[@id='chapters']/div[contains(@class, 'userstuff')]"
            " | //div[@id='chapters']"
        )
        content_html = _sanitize_fragment(single_nodes[0]) if single_nodes else ""
        ch_words = len(strip_html_to_text(content_html).split())
        chapters.append(
            {
                "chapter_number": 1,
                "ao3_chapter_id": None,
                "title": "",
                "published_at": published_at,
                "summary_html": "",
                "start_notes_html": "",
                "end_notes_html": "",
                "content_html": content_html,
                "words": words or ch_words,
            }
        )

    chapters_count = max(chapters_count, len(chapters))
    if chapters_expected is not None and chapters_count >= chapters_expected:
        is_complete = True

    return {
        "work_id": int(work_id),
        "title": title,
        "authors": authors,
        "rating": tags["rating"][0],
        "tags": tags,
        "language": language,
        "series": series_list,
        "words": words or sum(c["words"] for c in chapters),
        "chapters_count": chapters_count,
        "chapters_expected": chapters_expected,
        "is_complete": is_complete,
        "is_restricted": is_restricted,
        "published_at": published_at,
        "updated_at": updated_at,
        "ao3_comments": ao3_comments,
        "ao3_kudos": ao3_kudos,
        "ao3_bookmarks": ao3_bookmarks,
        "ao3_hits": ao3_hits,
        "summary_html": summary_html,
        "start_notes_html": start_notes_html,
        "end_notes_html": end_notes_html,
        "workskin_css": workskin_css,
        "chapters": chapters,
    }
