"""Offline EPUB 3 and AO3 Standalone HTML generator from archived SQLite work records."""

from __future__ import annotations

import html
import io
import re
import zipfile
from typing import Any

from lxml import etree, html as lxml_html

_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


def work_filename_slug(title: str, work_id: int) -> str:
    slug = _SLUG_RE.sub("_", (title or "").strip()).strip("_")[:60]
    return slug or f"work_{work_id}"


def _html_fragment_to_xhtml(fragment: str) -> str:
    """Convert arbitrary HTML fragment into strict, well-formed XHTML for EPUB readers."""
    if not fragment or not fragment.strip():
        return ""
    wrapped = f"<div>{fragment}</div>"
    try:
        el = lxml_html.fromstring(wrapped)
        # Drop any attributes with colons or invalid XML names
        for node in el.iter():
            if not isinstance(node.tag, str):
                continue
            for attr in list(node.attrib.keys()):
                if ":" in attr or not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", attr):
                    del node.attrib[attr]
        xml_bytes = etree.tostring(el, encoding="utf-8", method="xml")
        return xml_bytes.decode("utf-8")
    except Exception:
        return f"<p>{html.escape(fragment)}</p>"


def generate_standalone_html(work: dict[str, Any], ao3_base_url: str = "https://archiveofourown.org") -> bytes:
    """Generate an AO3-style standalone offline HTML file containing full metadata and all chapters."""
    esc = html.escape
    title = esc(work["title"])
    authors_html = ", ".join(
        esc(
            f"{a['pseud_name']} ({a['author_name']})"
            if a["pseud_name"] != a["author_name"]
            else a["pseud_name"]
        )
        for a in work.get("authors", [])
    )

    tags = work.get("tags", {})

    def _tag_row(label: str, items: list[str]) -> str:
        if not items:
            return ""
        joined = ", ".join(esc(i) for i in items)
        return f"<dt>{esc(label)}:</dt><dd>{joined}</dd>"

    series_parts = [
        f"Part {int(s['part_number'])} of {esc(s['title'])}"
        for s in work.get("series", [])
    ]

    meta_rows = "\n".join(
        filter(
            None,
            [
                _tag_row("Rating", tags.get("rating", [])),
                _tag_row("Archive Warning", tags.get("warning", [])),
                _tag_row("Category", tags.get("category", [])),
                _tag_row("Fandom", tags.get("fandom", [])),
                _tag_row("Relationship", tags.get("relationship", [])),
                _tag_row("Character", tags.get("character", [])),
                _tag_row("Additional Tags", tags.get("freeform", [])),
                f"<dt>Language:</dt><dd>{esc(work.get('language') or 'English')}</dd>",
                _tag_row("Series", series_parts),
                (
                    f"<dt>Stats:</dt><dd>Published: {esc(work.get('published_at') or 'Unknown')}"
                    + (
                        f" | Updated: {esc(work['updated_at'])}"
                        if work.get("updated_at") and work.get("updated_at") != work.get("published_at")
                        else ""
                    )
                    + f" | Words: {int(work.get('words') or 0):,}"
                    + f" | Chapters: {esc(work.get('chapters_display') or '1/1')}</dd>"
                ),
            ],
        )
    )

    chapters = work.get("chapters") or []
    multi = len(chapters) > 1
    chapters_html_list: list[str] = []
    for ch in chapters:
        ch_num = int(ch["chapter_number"])
        ch_title = ch.get("title") or ""
        heading = (
            f"Chapter {ch_num}: {esc(ch_title)}"
            if ch_title
            else f"Chapter {ch_num}"
        )
        blocks: list[str] = ['<div class="chapter">']
        if multi or ch_title:
            blocks.append(f'<h2 class="heading">{heading}</h2>')
        if ch.get("summary_html"):
            blocks.append(
                f'<div class="meta"><h3>Chapter Summary</h3><blockquote>{ch["summary_html"]}</blockquote></div>'
            )
        if ch.get("start_notes_html"):
            blocks.append(
                f'<div class="meta"><h3>Chapter Notes</h3><blockquote>{ch["start_notes_html"]}</blockquote></div>'
            )
        blocks.append(f'<div class="userstuff">{ch.get("content_html") or ""}</div>')
        if ch.get("end_notes_html"):
            blocks.append(
                f'<div class="meta"><h3>Chapter End Notes</h3><blockquote>{ch["end_notes_html"]}</blockquote></div>'
            )
        blocks.append("</div>")
        chapters_html_list.append("\n".join(blocks))

    workskin = work.get("workskin_css") or ""

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title} - {authors_html} [Archive of Our Own Local Backup]</title>
  <style>
    body {{ font-family: 'OpenDyslexic', Verdana, sans-serif; font-size: 19px; max-width: 46em; margin: 2em auto; padding: 0 1em; line-height: 2.05; letter-spacing: 0.02em; word-spacing: 0.08em; overflow-wrap: anywhere; word-break: break-word; color: #222; background: #fff; }}
    p, li, dd, dt, blockquote {{ overflow-wrap: anywhere; word-break: break-word; }}
    img {{ max-width: 100%; height: auto; }}
    p {{ margin: 0 0 1.9em; line-height: 2.05; }}
    h1, h2, h3, dl.tags {{ font-family: 'OpenDyslexic', Verdana, sans-serif; }}
    #preface {{ border-bottom: 1px solid #ccc; margin-bottom: 2.2em; padding-bottom: 1.2em; }}
    dl.tags {{ border: 1px solid #ccc; background: #fafafa; padding: 1em 1.25em; font-size: 0.92em; line-height: 1.85; }}
    dl.tags dt {{ font-weight: bold; float: left; clear: left; width: 12em; }}
    dl.tags dd {{ margin: 0 0 0.6em 12.5em; }}
    blockquote {{ border-left: 3px solid #900; margin: 0.85em 0 1.5em 0.5em; padding-left: 1em; }}
    .chapter {{ margin-bottom: 3.5em; }}
    .chapter h2.heading {{ border-bottom: 1px solid #ddd; padding-bottom: 0.35em; color: #900; }}
    #afterword {{ border-top: 1px solid #ccc; margin-top: 2.2em; padding-top: 1.2em; font-size: 0.92em; }}
    {workskin}
  </style>
</head>
<body>
  <div id="preface">
    <h1>{title}</h1>
    <div class="byline">by {authors_html}</div>
    <p><small>Original AO3 URL: <a href="{esc(ao3_base_url)}/works/{int(work['work_id'])}">{esc(ao3_base_url)}/works/{int(work['work_id'])}</a></small></p>
    <dl class="tags">
      {meta_rows}
    </dl>
    {f'<h3>Summary</h3><blockquote>{work["summary_html"]}</blockquote>' if work.get("summary_html") else ''}
    {f'<h3>Notes</h3><blockquote>{work["start_notes_html"]}</blockquote>' if work.get("start_notes_html") else ''}
  </div>
  <div id="workskin">
    <div id="chapters">
      {''.join(chapters_html_list)}
    </div>
  </div>
  <div id="afterword">
    {f'<h3>End Notes</h3><blockquote>{work["end_notes_html"]}</blockquote>' if work.get("end_notes_html") else ''}
    <p>Archived locally from Archive of Our Own (Work #{int(work['work_id'])}).</p>
  </div>
</body>
</html>
"""
    return doc.encode("utf-8")


EPUB_CSS = """
body { font-family: 'OpenDyslexic', Verdana, sans-serif; font-size: 1.15em; line-height: 2.0; letter-spacing: 0.02em; word-spacing: 0.08em; overflow-wrap: anywhere; word-break: break-word; margin: 1em; color: #111; }
p { margin: 0 0 1.85em; line-height: 2.0; }
h1, h2, h3 { font-family: 'OpenDyslexic', Verdana, sans-serif; color: #700; line-height: 1.45; }
dl.meta dt { font-weight: bold; margin-top: 0.6em; }
dl.meta dd { margin-left: 1em; margin-bottom: 0.45em; }
blockquote { border-left: 2px solid #900; margin-left: 0.5em; padding-left: 0.9em; }
.meta-box { border: 1px solid #ccc; padding: 0.9em; margin-bottom: 1.4em; font-size: 0.95em; line-height: 1.8; }
"""


def _xhtml_page(title: str, body_xhtml: str) -> bytes:
    page = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="style.css" />
</head>
<body>
{body_xhtml}
</body>
</html>
"""
    return page.encode("utf-8")


def generate_epub(work: dict[str, Any], ao3_base_url: str = "https://archiveofourown.org") -> bytes:
    """Generate a valid EPUB 3 archive (with EPUB 2 NCX compatibility) in memory."""
    esc = html.escape
    work_id = int(work["work_id"])
    title = work["title"]
    authors = work.get("authors") or [{"author_name": "Anonymous", "pseud_name": "Anonymous"}]
    authors_str = ", ".join(a["pseud_name"] for a in authors)
    tags = work.get("tags") or {}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1. mimetype MUST be first and uncompressed per OCF / EPUB spec
        zf.writestr(
            zipfile.ZipInfo("mimetype"),
            b"application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )

        # 2. META-INF/container.xml
        zf.writestr(
            "META-INF/container.xml",
            b"""<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
""",
        )

        # 3. Stylesheet (include author workskin adapted for #workskin wrapper)
        full_css = EPUB_CSS + "\n" + (work.get("workskin_css") or "")
        zf.writestr("OEBPS/style.css", full_css.encode("utf-8"))

        manifest_items: list[tuple[str, str, str]] = [
            ("css", "style.css", "text/css"),
        ]
        spine_ids: list[str] = []
        toc_entries: list[tuple[str, str]] = []

        # 4. Preface / Title & Tags page
        meta_lines: list[str] = []
        for label, key in (
            ("Rating", "rating"),
            ("Archive Warning", "warning"),
            ("Category", "category"),
            ("Fandom", "fandom"),
            ("Relationship", "relationship"),
            ("Character", "character"),
            ("Additional Tags", "freeform"),
        ):
            vals = tags.get(key) or []
            if vals:
                meta_lines.append(
                    f"<dt>{esc(label)}</dt><dd>{esc(', '.join(vals))}</dd>"
                )
        for s in work.get("series") or []:
            meta_lines.append(
                f"<dt>Series</dt><dd>Part {int(s['part_number'])} of {esc(s['title'])}</dd>"
            )
        meta_lines.append(
            f"<dt>Stats</dt><dd>Words: {int(work.get('words') or 0):,} | Chapters: {esc(work.get('chapters_display') or '1/1')} | Published: {esc(work.get('published_at') or 'Unknown')}</dd>"
        )

        preface_body = [
            f"<h1>{esc(title)}</h1>",
            f"<p><strong>by {esc(authors_str)}</strong></p>",
            f'<p><small>{esc(ao3_base_url)}/works/{work_id}</small></p>',
            f'<div class="meta-box"><dl class="meta">{"".join(meta_lines)}</dl></div>',
        ]
        if work.get("summary_html"):
            preface_body.append(
                f"<h2>Summary</h2><blockquote>{_html_fragment_to_xhtml(work['summary_html'])}</blockquote>"
            )
        if work.get("start_notes_html"):
            preface_body.append(
                f"<h2>Notes</h2><blockquote>{_html_fragment_to_xhtml(work['start_notes_html'])}</blockquote>"
            )

        zf.writestr(
            "OEBPS/preface.xhtml",
            _xhtml_page(f"{title} - Preface", "\n".join(preface_body)),
        )
        manifest_items.append(("preface", "preface.xhtml", "application/xhtml+xml"))
        spine_ids.append("preface")
        toc_entries.append(("Title & Metadata", "preface.xhtml"))

        # 5. Chapters
        chapters = work.get("chapters") or []
        for idx, ch in enumerate(chapters, start=1):
            ch_num = int(ch.get("chapter_number") or idx)
            ch_title = (ch.get("title") or "").strip()
            heading = f"Chapter {ch_num}: {ch_title}" if ch_title else f"Chapter {ch_num}"
            fname = f"chapter_{idx:03d}.xhtml"
            item_id = f"ch_{idx:03d}"

            ch_parts = ['<div id="workskin">', f"<h2>{esc(heading)}</h2>"]
            if ch.get("summary_html"):
                ch_parts.append(
                    f"<h3>Chapter Summary</h3><blockquote>{_html_fragment_to_xhtml(ch['summary_html'])}</blockquote>"
                )
            if ch.get("start_notes_html"):
                ch_parts.append(
                    f"<h3>Chapter Notes</h3><blockquote>{_html_fragment_to_xhtml(ch['start_notes_html'])}</blockquote>"
                )
            ch_parts.append(_html_fragment_to_xhtml(ch.get("content_html") or ""))
            if ch.get("end_notes_html"):
                ch_parts.append(
                    f"<h3>End Notes</h3><blockquote>{_html_fragment_to_xhtml(ch['end_notes_html'])}</blockquote>"
                )
            ch_parts.append("</div>")

            zf.writestr(f"OEBPS/{fname}", _xhtml_page(heading, "\n".join(ch_parts)))
            manifest_items.append((item_id, fname, "application/xhtml+xml"))
            spine_ids.append(item_id)
            toc_entries.append((heading, fname))

        # 6. Afterword if work has end notes
        if work.get("end_notes_html"):
            after_xhtml = (
                f"<h2>Work End Notes</h2><blockquote>{_html_fragment_to_xhtml(work['end_notes_html'])}</blockquote>"
            )
            zf.writestr(
                "OEBPS/afterword.xhtml",
                _xhtml_page("End Notes", after_xhtml),
            )
            manifest_items.append(("afterword", "afterword.xhtml", "application/xhtml+xml"))
            spine_ids.append("afterword")
            toc_entries.append(("End Notes", "afterword.xhtml"))

        # 7. EPUB 3 Navigation Document (nav.xhtml) & EPUB 2 NCX (toc.ncx)
        nav_lis = "\n".join(
            f'      <li><a href="{esc(href)}">{esc(label)}</a></li>'
            for label, href in toc_entries
        )
        nav_doc = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="en" lang="en">
<head><meta charset="utf-8" /><title>Table of Contents</title></head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>Table of Contents</h1>
    <ol>
{nav_lis}
    </ol>
  </nav>
</body>
</html>
"""
        zf.writestr("OEBPS/nav.xhtml", nav_doc.encode("utf-8"))

        ncx_points = "\n".join(
            f"""    <navPoint id="navPoint-{i}" playOrder="{i}">
      <navLabel><text>{esc(label)}</text></navLabel>
      <content src="{esc(href)}"/>
    </navPoint>"""
            for i, (label, href) in enumerate(toc_entries, start=1)
        )
        ncx_doc = f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="ao3-work-{work_id}"/>
  </head>
  <docTitle><text>{esc(title)}</text></docTitle>
  <navMap>
{ncx_points}
  </navMap>
</ncx>
"""
        zf.writestr("OEBPS/toc.ncx", ncx_doc.encode("utf-8"))

        # 8. Package OPF (content.opf)
        all_subjects: list[str] = []
        for k in ("fandom", "relationship", "character", "freeform"):
            all_subjects.extend(tags.get(k) or [])

        creators_xml = "\n".join(
            f"    <dc:creator>{esc(a['pseud_name'])}</dc:creator>" for a in authors
        )
        subjects_xml = "\n".join(
            f"    <dc:subject>{esc(subj)}</dc:subject>" for subj in all_subjects[:40]
        )
        manifest_xml = "\n".join(
            f'    <item id="{esc(i_id)}" href="{esc(href)}" media-type="{esc(mt)}"/>'
            for i_id, href, mt in manifest_items
        )
        spine_xml = "\n".join(
            f'    <itemref idref="{esc(s_id)}"/>' for s_id in spine_ids
        )
        mod_date = (work.get("updated_at") or work.get("published_at") or "2026-01-01")[:10]

        opf_doc = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="BookId">ao3-work-{work_id}</dc:identifier>
    <dc:title>{esc(title)}</dc:title>
    <dc:language>en</dc:language>
{creators_xml}
{subjects_xml}
    <dc:date>{esc(mod_date)}</dc:date>
    <meta property="dcterms:modified">{esc(mod_date)}T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
{manifest_xml}
  </manifest>
  <spine toc="ncx">
{spine_xml}
  </spine>
</package>
"""
        zf.writestr("OEBPS/content.opf", opf_doc.encode("utf-8"))

    return buf.getvalue()
