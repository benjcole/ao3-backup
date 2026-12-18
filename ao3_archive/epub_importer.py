"""Universal EPUB 2 & EPUB 3 parser for importing non-AO3 books and fanfic EPUBs into the local archive."""

from __future__ import annotations

import base64
import copy
import html
import io
import mimetypes
import posixpath
import re
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from lxml import etree, html as lxml_html

from ao3_archive.db import strip_html_to_text

MAX_EXTRACTED_TEXT_BYTES = 80 * 1024 * 1024  # 80 MB unzipped XHTML safety ceiling
MAX_INLINE_IMAGE_BYTES = 1_500_000  # 1.5 MB per embedded illustration
MAX_TOTAL_IMAGES_BYTES = 8_000_000  # 8 MB total inline images per book

_ISO_DATE_PREFIX_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_YEAR_ONLY_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_CHAPTER_NUM_PREFIX_RE = re.compile(
    r"^(?:chapter\s+\d+\s*[:.\-–—]?\s*|\d+\s*[:.)\-–—]\s*)",
    flags=re.IGNORECASE,
)

KNOWN_RATINGS = {
    "general audiences": "General Audiences",
    "teen and up audiences": "Teen And Up Audiences",
    "mature": "Mature",
    "explicit": "Explicit",
    "not rated": "Not Rated",
}

KNOWN_CATEGORIES = {
    "f/m": "F/M",
    "m/m": "M/M",
    "f/f": "F/F",
    "gen": "Gen",
    "multi": "Multi",
    "other": "Other",
}

KNOWN_WARNINGS = {
    "no archive warnings apply": "No Archive Warnings Apply",
    "creator chose not to use archive warnings": "Creator Chose Not To Use Archive Warnings",
    "chose not to use archive warnings": "Creator Chose Not To Use Archive Warnings",
    "graphic depictions of violence": "Graphic Depictions Of Violence",
    "major character death": "Major Character Death",
    "rape/non-con": "Rape/Non-Con",
    "underage": "Underage",
    "underage sex": "Underage Sex",
}

LANG_CODE_MAP = {
    "en": "English",
    "eng": "English",
    "es": "Español",
    "spa": "Español",
    "fr": "Français",
    "fre": "Français",
    "fra": "Français",
    "de": "Deutsch",
    "ger": "Deutsch",
    "deu": "Deutsch",
    "it": "Italiano",
    "pt": "Português",
    "ru": "Русский",
    "zh": "中文",
    "zho": "中文",
    "chi": "中文",
    "ja": "日本語",
    "jpn": "日本語",
    "ko": "한국어",
    "kor": "한국어",
}


class EPUBImportError(ValueError):
    """Raised when an uploaded file is not a valid or readable EPUB archive."""


def _normalize_zip_path(base_dir: str, rel_href: str) -> str:
    clean_href = unquote(rel_href.split("#", 1)[0].split("?", 1)[0]).strip()
    if not clean_href:
        return ""
    joined = posixpath.join(base_dir, clean_href) if base_dir else clean_href
    norm = posixpath.normpath(joined).lstrip("/")
    return norm


def _parse_xml_lenient(raw_bytes: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    return etree.fromstring(raw_bytes, parser=parser)


_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>", flags=re.IGNORECASE)


def _parse_html_doc(raw_text: str) -> lxml_html.HtmlElement:
    cleaned = _XML_DECL_RE.sub("", raw_text).strip()
    return lxml_html.fromstring(cleaned or "<html><body></body></html>")


def _decode_xhtml_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _parse_epub_date(raw_values: list[str]) -> str:
    for raw in raw_values:
        s = (raw or "").strip()
        if not s:
            continue
        m = _ISO_DATE_PREFIX_RE.search(s)
        if m:
            return m.group(1)
        ym = _YEAR_ONLY_RE.search(s)
        if ym:
            return f"{ym.group(1)}-01-01"
    return ""


def _normalize_language(raw_lang: str) -> str:
    cleaned = (raw_lang or "").strip()
    if not cleaned:
        return "English"
    primary = cleaned.lower().split("-", 1)[0].split("_", 1)[0]
    return LANG_CODE_MAP.get(primary, cleaned)


def _sanitize_epub_html_node(
    el: lxml_html.HtmlElement,
    *,
    chapter_zip_dir: str = "",
    zip_lookup: dict[str, str] | None = None,
    zf: zipfile.ZipFile | None = None,
    image_budget: list[int] | None = None,
) -> str:
    """Clean chapter/summary HTML, inline embedded EPUB illustrations safely, and strip scripts."""
    node = copy.deepcopy(el)

    for bad in node.xpath(
        ".//script | .//iframe | .//object | .//embed | .//style | .//link | .//meta | .//title"
    ):
        parent = bad.getparent()
        if parent is not None:
            if bad.tail:
                prev = bad.getprevious()
                if prev is not None:
                    prev.tail = (prev.tail or "") + bad.tail
                else:
                    parent.text = (parent.text or "") + bad.tail
            parent.remove(bad)

    # Convert SVG <image href/xlink:href="..."> wrappers (common for EPUB covers/illustrations) into <img>
    if zf is not None and zip_lookup is not None:
        for svg_img in list(node.xpath(".//*[local-name()='svg']//*[local-name()='image']")):
            img_href = ""
            for attr_k, attr_v in svg_img.attrib.items():
                if attr_k.endswith("href") and attr_v:
                    img_href = str(attr_v)
                    break
            svg_el = svg_img
            while svg_el is not None and not str(svg_el.tag).endswith("svg"):
                svg_el = svg_el.getparent()
            if img_href and svg_el is not None and svg_el.getparent() is not None:
                replacement = lxml_html.Element("img")
                replacement.set("src", img_href)
                svg_el.getparent().replace(svg_el, replacement)

    # Inline local EPUB images as data: URIs (within budget) or drop broken internal paths
    for img in list(node.xpath(".//img")):
        src = (img.get("src") or "").strip()
        if not src or src.startswith("data:"):
            continue
        if src.startswith(("http://", "https://")):
            continue
        resolved = _normalize_zip_path(chapter_zip_dir, src)
        real_name = (zip_lookup or {}).get(resolved.lower())
        inlined = False
        if zf is not None and real_name and image_budget is not None:
            try:
                info = zf.getinfo(real_name)
                if (
                    0 < info.file_size <= MAX_INLINE_IMAGE_BYTES
                    and (image_budget[0] + info.file_size) <= MAX_TOTAL_IMAGES_BYTES
                ):
                    raw_img = zf.read(real_name)
                    mime, _ = mimetypes.guess_type(real_name)
                    if not mime or not mime.startswith("image/"):
                        mime = "image/jpeg"
                    b64 = base64.b64encode(raw_img).decode("ascii")
                    img.set("src", f"data:{mime};base64,{b64}")
                    image_budget[0] += info.file_size
                    inlined = True
            except Exception:
                inlined = False
        if not inlined:
            parent = img.getparent()
            if parent is not None:
                parent.remove(img)

    # Strip event handlers and internal broken relative links (keep anchor text!)
    for child in list(node.iter()):
        if not isinstance(child.tag, str):
            continue
        for attr in list(child.attrib.keys()):
            low = attr.lower()
            if low.startswith("on") or ":" in low:
                del child.attrib[attr]
        if child.tag.lower() == "a":
            href = (child.get("href") or "").strip()
            if href and not href.startswith(("http://", "https://", "mailto:", "#")):
                del child.attrib["href"]

    parts: list[str] = []
    if node.text and node.text.strip():
        parts.append(html.escape(node.text))
    for child in node:
        parts.append(etree.tostring(child, encoding="unicode", method="html"))
    return "".join(parts).strip()


def _format_description_to_html(raw_desc: str) -> str:
    s = (raw_desc or "").strip()
    if not s:
        return ""
    if "<p" in s.lower() or "<br" in s.lower() or "<div" in s.lower():
        try:
            el = lxml_html.fromstring(f"<div>{s}</div>")
            return _sanitize_epub_html_node(el)
        except Exception:
            pass
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", s) if p.strip()]
    if not paragraphs:
        paragraphs = [s]
    return "".join(
        "<p>" + "<br />".join(html.escape(line) for line in p.splitlines()) + "</p>"
        for p in paragraphs
    )


def _extract_toc_map(
    zf: zipfile.ZipFile,
    zip_lookup: dict[str, str],
    opf_dir: str,
    manifest: dict[str, tuple[str, str, str]],
) -> dict[str, str]:
    """
    Build {normalized_zip_path: chapter_title} (and {path#frag: title})
    from EPUB 3 nav.xhtml and/or EPUB 2 toc.ncx.
    """
    toc_map: dict[str, str] = {}

    # 1. EPUB 3 nav document (properties="nav")
    for _item_id, (href_path, _mtype, props) in manifest.items():
        if "nav" in props.split():
            real_name = zip_lookup.get(href_path.lower())
            if not real_name:
                continue
            try:
                nav_text = _decode_xhtml_bytes(zf.read(real_name))
                nav_doc = _parse_html_doc(nav_text)
                nav_dir = posixpath.dirname(href_path)
                links = nav_doc.xpath("//nav//a[@href]") or nav_doc.xpath("//a[@href]")
                for a in links:
                    label = " ".join(" ".join(a.itertext()).split()).strip()
                    raw_href = (a.get("href") or "").strip()
                    if not label or not raw_href:
                        continue
                    norm_file = _normalize_zip_path(nav_dir, raw_href)
                    frag = raw_href.split("#", 1)[1] if "#" in raw_href else ""
                    if norm_file:
                        toc_map.setdefault(norm_file.lower(), label)
                        if frag:
                            toc_map.setdefault(f"{norm_file.lower()}#{frag}", label)
            except Exception:
                pass

    # 2. EPUB 2 NCX (application/x-dtbncx+xml)
    for _item_id, (href_path, mtype, _props) in manifest.items():
        if "dtbncx" in mtype.lower() or href_path.lower().endswith(".ncx"):
            real_name = zip_lookup.get(href_path.lower())
            if not real_name:
                continue
            try:
                ncx_root = _parse_xml_lenient(zf.read(real_name))
                ncx_dir = posixpath.dirname(href_path)
                for np in ncx_root.xpath(".//*[local-name()='navPoint']"):
                    texts = np.xpath(
                        "./*[local-name()='navLabel']/*[local-name()='text']/text()"
                    )
                    srcs = np.xpath("./*[local-name()='content']/@src")
                    if not texts or not srcs:
                        continue
                    label = " ".join(texts[0].split()).strip()
                    raw_src = str(srcs[0]).strip()
                    norm_file = _normalize_zip_path(ncx_dir, raw_src)
                    frag = raw_src.split("#", 1)[1] if "#" in raw_src else ""
                    if label and norm_file:
                        toc_map.setdefault(norm_file.lower(), label)
                        if frag:
                            toc_map.setdefault(f"{norm_file.lower()}#{frag}", label)
            except Exception:
                pass

    return toc_map


def parse_epub_bytes(
    epub_bytes: bytes,
    *,
    filename: str = "book.epub",
    override_fandom: str = "",
    override_rating: str = "",
    extra_tags: str = "",
    source_label_override: str = "",
) -> dict[str, Any]:
    """
    Parse an EPUB 2 or EPUB 3 file into our archive's normalized work_data dictionary.
    Works seamlessly for commercial novels, Calibre/WebToEpub/FanFicFare/FicHub EPUBs, and AO3 EPUBs.
    """
    if not epub_bytes or len(epub_bytes) < 22:
        raise EPUBImportError("Uploaded file is empty or too small to be an EPUB.")

    try:
        zf = zipfile.ZipFile(io.BytesIO(epub_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise EPUBImportError(
            f"'{filename}' is not a valid EPUB / ZIP archive."
        ) from exc

    with zf:
        names = zf.namelist()
        if not names:
            raise EPUBImportError(f"'{filename}' is an empty archive.")

        zip_lookup: dict[str, str] = {n.lstrip("/").lower(): n for n in names}

        # Locate OPF package document via META-INF/container.xml (or scan *.opf)
        opf_zip_path = ""
        container_real = zip_lookup.get("meta-inf/container.xml")
        if container_real:
            try:
                c_root = _parse_xml_lenient(zf.read(container_real))
                rf_paths = c_root.xpath(".//*[local-name()='rootfile']/@full-path")
                if rf_paths:
                    opf_zip_path = str(rf_paths[0]).lstrip("/")
            except Exception:
                pass

        if not opf_zip_path or opf_zip_path.lower() not in zip_lookup:
            opf_candidates = [n for n in names if n.lower().endswith(".opf")]
            if not opf_candidates:
                raise EPUBImportError(
                    f"Could not find an OPF package metadata file inside '{filename}'."
                )
            opf_zip_path = opf_candidates[0].lstrip("/")

        opf_real = zip_lookup[opf_zip_path.lower()]
        opf_dir = posixpath.dirname(opf_zip_path)
        opf_root = _parse_xml_lenient(zf.read(opf_real))

        def _dc_list(local_name: str) -> list[str]:
            vals = opf_root.xpath(
                f".//*[local-name()='metadata']//*[local-name()='{local_name}']/text()"
            )
            return [" ".join(str(v).split()).strip() for v in vals if str(v).strip()]

        fallback_title = Path(filename).stem.replace("_", " ").strip() or "Imported Book"
        titles = _dc_list("title")
        title = titles[0] if titles else fallback_title

        creators = _dc_list("creator")
        authors = (
            [{"author_name": c, "pseud_name": c} for c in creators]
            if creators
            else [{"author_name": "Unknown Author", "pseud_name": "Unknown Author"}]
        )

        langs = _dc_list("language")
        language = _normalize_language(langs[0] if langs else "English")

        descriptions = opf_root.xpath(
            ".//*[local-name()='metadata']//*[local-name()='description']/text()"
        )
        summary_html = (
            _format_description_to_html(str(descriptions[0])) if descriptions else ""
        )

        dates = _dc_list("date") + [
            str(v)
            for v in opf_root.xpath(
                ".//*[local-name()='metadata']//*[local-name()='meta' and contains(@property, 'modified')]/text()"
            )
        ]
        published_at = _parse_epub_date(dates)

        # Optional Calibre / EPUB3 series detection
        calibre_series = opf_root.xpath(
            ".//*[local-name()='metadata']//*[local-name()='meta' and @name='calibre:series']/@content"
        )
        ep3_collection = opf_root.xpath(
            ".//*[local-name()='metadata']//*[local-name()='meta' and @property='belongs-to-collection']/text()"
        )
        detected_series_name = (
            str(calibre_series[0]).strip()
            if calibre_series
            else (str(ep3_collection[0]).strip() if ep3_collection else "")
        )

        # Classify subjects into AO3 tag categories
        subjects = _dc_list("subject")
        ratings: list[str] = []
        warnings: list[str] = []
        categories: list[str] = []
        fandoms: list[str] = []
        freeforms: list[str] = []

        for subj in subjects:
            for part in [p.strip() for p in subj.split(",") if p.strip()] or [subj]:
                low = part.lower()
                if low in KNOWN_RATINGS:
                    val = KNOWN_RATINGS[low]
                    if val not in ratings:
                        ratings.append(val)
                elif low in KNOWN_CATEGORIES:
                    val = KNOWN_CATEGORIES[low]
                    if val not in categories:
                        categories.append(val)
                elif low in KNOWN_WARNINGS:
                    val = KNOWN_WARNINGS[low]
                    if val not in warnings:
                        warnings.append(val)
                elif low.startswith("fandom:"):
                    f_val = part.split(":", 1)[1].strip()
                    if f_val and f_val not in fandoms:
                        fandoms.append(f_val)
                else:
                    if part not in freeforms:
                        freeforms.append(part)

        if override_rating and override_rating.lower() in KNOWN_RATINGS:
            ratings = [KNOWN_RATINGS[override_rating.lower()]]
        elif not ratings:
            ratings = ["Not Rated"]

        if not warnings:
            warnings = ["No Archive Warnings Apply"]

        if override_fandom.strip():
            for f_item in [f.strip() for f in override_fandom.split(",") if f.strip()]:
                if f_item not in fandoms:
                    fandoms.insert(0, f_item)
        elif not fandoms:
            if detected_series_name:
                fandoms = [detected_series_name]
            else:
                fandoms = ["Books & Literature (Imported)"]

        if extra_tags.strip():
            for et in [t.strip() for t in extra_tags.split(",") if t.strip()]:
                if et not in freeforms:
                    freeforms.append(et)
        if "Imported EPUB" not in freeforms:
            freeforms.append("Imported EPUB")

        # Parse Manifest & Spine
        manifest: dict[str, tuple[str, str, str]] = {}
        for item in opf_root.xpath(".//*[local-name()='manifest']/*[local-name()='item']"):
            item_id = (item.get("id") or "").strip()
            href = (item.get("href") or "").strip()
            mtype = (item.get("media-type") or "").strip()
            props = (item.get("properties") or "").strip()
            if item_id and href:
                manifest[item_id] = (_normalize_zip_path(opf_dir, href), mtype, props)

        toc_map = _extract_toc_map(zf, zip_lookup, opf_dir, manifest)

        spine_refs: list[tuple[str, bool]] = []
        for itemref in opf_root.xpath(".//*[local-name()='spine']/*[local-name()='itemref']"):
            idref = (itemref.get("idref") or "").strip()
            is_linear = (itemref.get("linear") or "yes").lower() != "no"
            if idref in manifest:
                spine_refs.append((idref, is_linear))

        if not spine_refs:
            # Fallback if spine is missing: all XHTML/HTML items in manifest order
            for item_id, (_hp, mtype, _pr) in manifest.items():
                if "html" in mtype.lower():
                    spine_refs.append((item_id, True))

        raw_candidates: list[dict[str, Any]] = []
        extracted_bytes_total = 0
        image_budget = [0]

        for idref, is_linear in spine_refs:
            href_path, mtype, props = manifest[idref]
            if "nav" in props.split():
                continue
            if mtype and "html" not in mtype.lower() and "xml" not in mtype.lower():
                continue
            real_name = zip_lookup.get(href_path.lower())
            if not real_name:
                continue

            info = zf.getinfo(real_name)
            extracted_bytes_total += info.file_size
            if extracted_bytes_total > MAX_EXTRACTED_TEXT_BYTES:
                raise EPUBImportError(
                    f"EPUB '{filename}' exceeds 80 MB unzipped text safety limit."
                )

            raw_xhtml = _decode_xhtml_bytes(zf.read(real_name))
            if not raw_xhtml.strip():
                continue
            try:
                doc = _parse_html_doc(raw_xhtml)
            except Exception:
                continue

            body_nodes = doc.xpath(".//body")
            body_el = body_nodes[0] if body_nodes else doc
            chapter_dir = posixpath.dirname(href_path)

            # Determine candidate title from TOC map -> first h1/h2/h3 -> <title>
            toc_title = toc_map.get(href_path.lower(), "")
            heading_nodes = body_el.xpath(".//h1 | .//h2 | .//h3")
            first_heading = (
                " ".join(" ".join(heading_nodes[0].itertext()).split()).strip()
                if heading_nodes
                else ""
            )
            doc_titles = doc.xpath(".//head/title/text()")
            head_title = " ".join(str(doc_titles[0]).split()).strip() if doc_titles else ""

            raw_ch_title = toc_title or first_heading or head_title
            # If the top heading inside body is identical to our chapter heading, remove it so it isn't rendered twice
            if heading_nodes and first_heading and raw_ch_title:
                norm_h = _CHAPTER_NUM_PREFIX_RE.sub("", first_heading).strip().lower()
                norm_t = _CHAPTER_NUM_PREFIX_RE.sub("", raw_ch_title).strip().lower()
                if norm_h and (norm_h == norm_t or first_heading.strip().lower() == raw_ch_title.strip().lower()):
                    h_parent = heading_nodes[0].getparent()
                    if h_parent is not None:
                        h_parent.remove(heading_nodes[0])

            clean_title = _CHAPTER_NUM_PREFIX_RE.sub("", raw_ch_title).strip()
            if clean_title.lower() == title.strip().lower() and len(spine_refs) > 1:
                clean_title = ""

            content_html = _sanitize_epub_html_node(
                body_el,
                chapter_zip_dir=chapter_dir,
                zip_lookup=zip_lookup,
                zf=zf,
                image_budget=image_budget,
            )
            plain_text = strip_html_to_text(content_html)
            word_count = len(plain_text.split())
            has_img = "<img " in content_html.lower()

            if word_count == 0 and not has_img:
                continue

            base_lower = posixpath.basename(href_path).lower()
            is_frontmatter_wrapper = (
                not is_linear
                or base_lower in ("cover.xhtml", "cover.html", "toc.xhtml", "toc.html", "nav.xhtml", "preface.xhtml")
                or clean_title.lower() in ("table of contents", "contents", "cover", "title & metadata")
            )

            raw_candidates.append(
                {
                    "title": clean_title,
                    "content_html": content_html,
                    "words": word_count,
                    "has_img": has_img,
                    "is_frontmatter_wrapper": is_frontmatter_wrapper,
                }
            )

        if not raw_candidates:
            raise EPUBImportError(
                f"Could not extract any readable chapters from '{filename}' (check that it is not DRM-encrypted)."
            )

        # Filter out pure TOC / AO3-export preface wrappers when real narrative chapters exist
        substantive = [
            c
            for c in raw_candidates
            if not (c["is_frontmatter_wrapper"] and c["words"] < 120 and not c["has_img"])
        ]
        selected_items = substantive if substantive else raw_candidates

        chapters: list[dict[str, Any]] = []
        for idx, item in enumerate(selected_items, start=1):
            chapters.append(
                {
                    "chapter_number": idx,
                    "ao3_chapter_id": None,
                    "title": item["title"],
                    "published_at": published_at if idx == 1 else "",
                    "summary_html": "",
                    "start_notes_html": "",
                    "end_notes_html": "",
                    "content_html": item["content_html"],
                    "words": int(item["words"]),
                }
            )

        total_words = sum(c["words"] for c in chapters)
        source_label = source_label_override.strip() or filename

        return {
            "title": title,
            "authors": authors,
            "rating": ratings[0],
            "tags": {
                "rating": ratings,
                "warning": warnings,
                "category": categories,
                "fandom": fandoms,
                "relationship": [],
                "character": [],
                "freeform": freeforms,
            },
            "language": language,
            "series": [],
            "words": total_words,
            "chapters_count": len(chapters),
            "chapters_expected": len(chapters),
            "is_complete": True,
            "is_restricted": False,
            "published_at": published_at,
            "updated_at": published_at,
            "ao3_comments": 0,
            "ao3_kudos": 0,
            "ao3_bookmarks": 0,
            "ao3_hits": 0,
            "summary_html": summary_html,
            "start_notes_html": "",
            "end_notes_html": "",
            "workskin_css": "",
            "chapters": chapters,
            "source_type": "epub",
            "source_label": source_label,
        }
