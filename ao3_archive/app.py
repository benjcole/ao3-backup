"""Main AO3 web application routes, template helpers, tag encoding, and reader views."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from ao3_archive.db import TAG_TYPES, ArchiveDB, WorkFilter, strip_html_to_text
from ao3_archive.epub_importer import EPUBImportError, parse_epub_bytes
from ao3_archive.exporter import (
    generate_epub,
    generate_standalone_html,
    work_filename_slug,
)
from ao3_archive.sync import SyncManager, extract_work_id
from ao3_archive.web import Request, Response, WebApp, json_response, redirect
from config import Config

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

AVAILABLE_SKINS = {
    "default": "Default (AO3 Crimson)",
    "reversi": "Reversi (AO3 Dark Mode)",
    "sepia": "Warm Sepia (Paper)",
    "oled": "OLED Pure Black",
    "snow_blue": "Snow Blue",
    "low_vision": "Low Vision Default",
}

AVAILABLE_FONTS: dict[str, tuple[str, str]] = {
    "opendyslexic": (
        "OpenDyslexic (Dyslexia-Friendly)",
        "'OpenDyslexic', Verdana, Helvetica, sans-serif",
    ),
    "sans": (
        "Verdana / Clean Sans-Serif",
        "Verdana, 'Lucida Grande', 'Segoe UI', Helvetica, Arial, sans-serif",
    ),
    "serif": (
        "Georgia / Classic Book Serif",
        "Georgia, 'Palatino Linotype', 'Book Antiqua', 'Times New Roman', serif",
    ),
    "system": (
        "Device System UI Font",
        "system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
    ),
    "mono": (
        "Monospace",
        "ui-monospace, 'Cascadia Code', 'Fira Mono', Consolas, monospace",
    ),
}

DEFAULT_FONT_ID = "opendyslexic"
DEFAULT_FONT_SIZE_PX = 19
MIN_FONT_SIZE_PX = 12
MAX_FONT_SIZE_PX = 36

DEFAULT_LINE_HEIGHT = 2.08
MIN_LINE_HEIGHT = 1.35
MAX_LINE_HEIGHT = 2.80

DEFAULT_PARA_SPACING = 1.95
MIN_PARA_SPACING = 0.80
MAX_PARA_SPACING = 3.50

_HTML_TAG_OR_ENTITY_RE = re.compile(r"(<[^>]+>|&[A-Za-z0-9#]+;)")
_NBSP_RUN_RE = re.compile(r"(?:\u00a0|&nbsp;){3,}", flags=re.IGNORECASE)
_LONG_TOKEN_RE = re.compile(r"\S{20,}")


def format_safe_prose_html(raw_html: str | None) -> Markup:
    """
    Normalize excessive non-breaking space runs and insert invisible <wbr> break opportunities
    inside 20+ char unbroken text tokens (like '----------------------------------------' or
    'HAHAHAHAHAHAHAHAHAHA!') strictly outside HTML tags and entities.
    """
    if not raw_html:
        return Markup("")
    cleaned = _NBSP_RUN_RE.sub(" ", raw_html)
    parts = _HTML_TAG_OR_ENTITY_RE.split(cleaned)
    out: list[str] = []
    for chunk in parts:
        if not chunk:
            continue
        if chunk.startswith("<") or (chunk.startswith("&") and chunk.endswith(";")):
            out.append(chunk)
        else:
            out.append(
                _LONG_TOKEN_RE.sub(
                    lambda m: "<wbr>".join(
                        m.group(0)[i : i + 12] for i in range(0, len(m.group(0)), 12)
                    ),
                    chunk,
                )
            )
    return Markup("".join(out))


def compute_static_version() -> str:
    """Compute a short content hash over CSS files so Cloudflare and mobile browsers bust cache automatically."""
    h = hashlib.sha256()
    css_dir = STATIC_DIR / "css"
    if css_dir.is_dir():
        for p in sorted(css_dir.glob("*.css")):
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


def encode_ao3_tag(tag_name: str) -> str:
    """Encode AO3 tag names for /tags/<tag>/works URLs using AO3's *s* slash convention."""
    escaped = (
        tag_name.replace("/", "*s*")
        .replace(".", "*d*")
        .replace("?", "*q*")
        .replace("#", "*h*")
    )
    return quote(escaped, safe="*")


def decode_ao3_tag(encoded_tag: str) -> str:
    return (
        encoded_tag.replace("*s*", "/")
        .replace("*d*", ".")
        .replace("*q*", "?")
        .replace("*h*", "#")
    )


def format_ao3_date(iso_date: str | None) -> str:
    """Render '2026-12-13' in AO3 blurb style '13 Dec 2026'."""
    if not iso_date:
        return ""
    s = iso_date[:10]
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
        return dt.strftime("%d %b %Y").lstrip("0")
    except ValueError:
        return s


def format_number(val: int | None) -> str:
    return f"{int(val or 0):,}"


def rating_icon_info(rating: str) -> dict[str, str]:
    r = (rating or "").lower()
    if r.startswith("general"):
        return {"cls": "rating-general-audience", "symbol": "G", "title": "General Audiences"}
    if r.startswith("teen"):
        return {"cls": "rating-teen", "symbol": "T", "title": "Teen And Up Audiences"}
    if r.startswith("mature"):
        return {"cls": "rating-mature", "symbol": "M", "title": "Mature"}
    if r.startswith("explicit"):
        return {"cls": "rating-explicit", "symbol": "E", "title": "Explicit"}
    return {"cls": "rating-notrated", "symbol": " ", "title": "Not Rated"}


def category_icon_info(categories: list[str]) -> dict[str, str]:
    cats = [c.strip() for c in categories if c.strip()]
    if not cats:
        return {"cls": "category-none", "symbol": " ", "title": "No category"}
    if len(cats) > 1 or "Multi" in cats:
        return {"cls": "category-multi", "symbol": "⊞", "title": ", ".join(cats)}
    c = cats[0]
    mapping = {
        "F/M": {"cls": "category-het", "symbol": "♀♂", "title": "F/M"},
        "M/M": {"cls": "category-slash", "symbol": "♂♂", "title": "M/M"},
        "F/F": {"cls": "category-femslash", "symbol": "♀♀", "title": "F/F"},
        "Gen": {"cls": "category-gen", "symbol": "○", "title": "Gen"},
        "Other": {"cls": "category-other", "symbol": "Ø", "title": "Other"},
    }
    return mapping.get(c, {"cls": "category-other", "symbol": "Ø", "title": c})


def warning_icon_info(warnings: list[str]) -> dict[str, str]:
    w_joined = ", ".join(warnings) if warnings else "No Archive Warnings Apply"
    lower = [w.lower() for w in warnings]
    if not lower or all("no archive warnings apply" in w for w in lower):
        return {"cls": "warning-no", "symbol": " ", "title": w_joined}
    if any("chose not to use" in w for w in lower) and len(lower) == 1:
        return {"cls": "warning-choosenotto", "symbol": "?", "title": w_joined}
    return {"cls": "warning-yes", "symbol": "!", "title": w_joined}


def complete_icon_info(is_complete: bool | int) -> dict[str, str]:
    if is_complete:
        return {"cls": "complete-yes", "symbol": "✓", "title": "Complete Work"}
    return {"cls": "complete-no", "symbol": "⊘", "title": "Work in Progress"}


def parse_work_filter_from_request(
    req: Request,
    *,
    tag_name: str = "",
    author: str = "",
    only_bookmarked: bool = False,
    only_to_read_local: bool = False,
    only_on_ao3_to_read: bool = False,
    only_history: bool = False,
) -> WorkFilter:
    args = req.args
    include_tags: dict[str, list[str]] = {}
    exclude_tags: dict[str, list[str]] = {}
    for t_type in TAG_TYPES:
        inc = args.getlist(f"include_{t_type}")
        exc = args.getlist(f"exclude_{t_type}")
        if inc:
            include_tags[t_type] = inc
        if exc:
            exclude_tags[t_type] = exc

    other_inc_raw = args.get("other_tag_names", "")
    other_exc_raw = args.get("excluded_tag_names", "")
    other_inc = [t.strip() for t in other_inc_raw.split(",") if t.strip()]
    other_exc = [t.strip() for t in other_exc_raw.split(",") if t.strip()]

    def _opt_int(val: str) -> int | None:
        cleaned = val.replace(",", "").strip()
        return int(cleaned) if cleaned.isdigit() else None

    page_raw = args.get("page", "1")
    page = int(page_raw) if page_raw.isdigit() else 1

    return WorkFilter(
        query=args.get("query", "").strip(),
        title=args.get("title", "").strip(),
        author=author or args.get("author", "").strip(),
        tag_name=tag_name,
        only_bookmarked=only_bookmarked,
        only_recs=args.get("recs_only", "").lower() in ("1", "true", "yes"),
        only_to_read_local=only_to_read_local,
        only_on_ao3_to_read=only_on_ao3_to_read,
        only_history=only_history,
        source_type=args.get("source_type", "").strip(),
        complete=args.get("complete", ""),
        crossover=args.get("crossover", ""),
        words_from=_opt_int(args.get("words_from", "")),
        words_to=_opt_int(args.get("words_to", "")),
        date_from=args.get("date_from", "").strip(),
        date_to=args.get("date_to", "").strip(),
        language=args.get("language", "").strip(),
        sort_column=args.get("sort_column", "revised_at") or "revised_at",
        include_tags=include_tags,
        exclude_tags=exclude_tags,
        other_tag_names=other_inc,
        excluded_tag_names=other_exc,
        page=max(1, page),
        per_page=20,
    )


def create_app(
    config: Config | None = None,
    db: ArchiveDB | None = None,
    sync_manager: SyncManager | None = None,
) -> WebApp:
    cfg = config or Config.from_env()
    archive_db = db or ArchiveDB(cfg.db_path)
    sync_mgr = sync_manager or SyncManager(cfg, archive_db)

    static_v = compute_static_version()

    jinja_env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    jinja_env.filters["ao3_tag_url"] = encode_ao3_tag
    jinja_env.filters["ao3_date"] = format_ao3_date
    jinja_env.filters["num"] = format_number
    jinja_env.filters["safe_html"] = format_safe_prose_html
    jinja_env.filters["plain_text"] = strip_html_to_text
    jinja_env.filters["raw_css"] = lambda s: Markup(s or "")
    jinja_env.filters["slug"] = work_filename_slug
    jinja_env.globals.update(
        rating_icon=rating_icon_info,
        category_icon=category_icon_info,
        warning_icon=warning_icon_info,
        complete_icon=complete_icon_info,
        available_skins=AVAILABLE_SKINS,
        available_fonts={k: v[0] for k, v in AVAILABLE_FONTS.items()},
        static_v=static_v,
    )

    web = WebApp(static_dir=STATIC_DIR)
    # Expose components on the WSGI callable for run.py & tests
    web.config = cfg  # type: ignore[attr-defined]
    web.db = archive_db  # type: ignore[attr-defined]
    web.sync_manager = sync_mgr  # type: ignore[attr-defined]

    def get_active_skin(req: Request) -> str:
        cookie_skin = req.cookies.get("ao3_skin", "")
        if cookie_skin in AVAILABLE_SKINS:
            return cookie_skin
        db_skin = archive_db.get_setting("default_skin", "default")
        return db_skin if db_skin in AVAILABLE_SKINS else "default"

    def get_active_font(req: Request) -> tuple[str, str]:
        cookie_font = req.cookies.get("ao3_font", "")
        font_id = (
            cookie_font
            if cookie_font in AVAILABLE_FONTS
            else archive_db.get_setting("default_font", DEFAULT_FONT_ID)
        )
        if font_id not in AVAILABLE_FONTS:
            font_id = DEFAULT_FONT_ID
        return font_id, AVAILABLE_FONTS[font_id][1]

    def get_active_font_size(req: Request) -> int:
        raw = req.cookies.get("ao3_font_size", "") or archive_db.get_setting(
            "default_font_size", str(DEFAULT_FONT_SIZE_PX)
        )
        try:
            px = int(str(raw).strip())
        except ValueError:
            px = DEFAULT_FONT_SIZE_PX
        return max(MIN_FONT_SIZE_PX, min(MAX_FONT_SIZE_PX, px))

    def get_active_spacing(req: Request) -> tuple[float, float]:
        lh_raw = req.cookies.get("ao3_line_height", "") or archive_db.get_setting(
            "default_line_height", f"{DEFAULT_LINE_HEIGHT:.2f}"
        )
        ps_raw = req.cookies.get("ao3_para_spacing", "") or archive_db.get_setting(
            "default_para_spacing", f"{DEFAULT_PARA_SPACING:.2f}"
        )
        try:
            lh = float(str(lh_raw).strip())
        except ValueError:
            lh = DEFAULT_LINE_HEIGHT
        try:
            ps = float(str(ps_raw).strip())
        except ValueError:
            ps = DEFAULT_PARA_SPACING
        lh = round(max(MIN_LINE_HEIGHT, min(MAX_LINE_HEIGHT, lh)), 2)
        ps = round(max(MIN_PARA_SPACING, min(MAX_PARA_SPACING, ps)), 2)
        return lh, ps

    def render(
        req: Request,
        template_name: str,
        *,
        status: int = 200,
        clear_flash: bool = True,
        **ctx: Any,
    ) -> Response:
        eff_creds = sync_mgr.get_effective_credentials()
        flash_msg = req.cookies.get("ao3_flash", "")
        flash_kind = req.cookies.get("ao3_flash_kind", "notice")
        active_font, active_font_stack = get_active_font(req)
        active_font_size = get_active_font_size(req)
        active_line_height, active_para_spacing = get_active_spacing(req)
        base_ctx = {
            "req": req,
            "active_skin": get_active_skin(req),
            "active_font": active_font,
            "active_font_stack": active_font_stack,
            "active_font_size": active_font_size,
            "active_line_height": active_line_height,
            "active_para_spacing": active_para_spacing,
            "ao3_username": eff_creds["username"],
            "ao3_base_url": cfg.ao3_base_url,
            "sync_status": sync_mgr.get_status(),
            "archive_stats": archive_db.get_archive_stats(),
            "flash_msg": flash_msg,
            "flash_kind": flash_kind,
        }
        base_ctx.update(ctx)
        html_out = jinja_env.get_template(template_name).render(**base_ctx)
        resp = Response(body=html_out, status=status)
        if flash_msg and clear_flash:
            resp.set_cookie("ao3_flash", "", max_age=0)
            resp.set_cookie("ao3_flash_kind", "", max_age=0)
        return resp

    def redirect_with_flash(
        location: str, message: str, kind: str = "notice"
    ) -> Response:
        resp = redirect(location)
        resp.set_cookie("ao3_flash", quote(message), max_age=60)
        resp.set_cookie("ao3_flash_kind", kind, max_age=60)
        return resp

    def error_view(req: Request, status: int, message: str) -> Response:
        return render(
            req,
            "error.html",
            status=status,
            error_status=status,
            error_message=message,
        )

    web.error_handler = error_view

    # ------------------------------------------------------------------
    # Home & Fandoms
    # ------------------------------------------------------------------
    @web.route("/")
    def home(req: Request) -> Response:
        top_fandoms = archive_db.get_top_fandoms(limit=16)
        recent = archive_db.search_works(
            WorkFilter(sort_column="revised_at", per_page=8)
        )["works"]
        continue_reading = archive_db.get_continue_reading(limit=4)
        updated_unread = archive_db.get_updated_unread_works(limit=6)
        eff_creds = sync_mgr.get_effective_credentials()
        return render(
            req,
            "home.html",
            top_fandoms=top_fandoms,
            recent_works=recent,
            continue_reading=continue_reading,
            updated_unread_works=updated_unread,
            eff_creds=eff_creds,
        )

    @web.route("/media")
    @web.route("/fandoms")
    def media_directory(req: Request) -> Response:
        fandoms = archive_db.get_fandoms_directory()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for f in fandoms:
            first_char = f["name"][0].upper() if f["name"] else "#"
            bucket = first_char if first_char.isalpha() else "#"
            grouped.setdefault(bucket, []).append(f)
        letters = sorted(grouped.keys())
        return render(
            req,
            "media.html",
            fandoms=fandoms,
            grouped_fandoms=grouped,
            letters=letters,
        )

    # ------------------------------------------------------------------
    # Browse Works, Tags, Authors, Series, & Advanced Search
    # ------------------------------------------------------------------
    @web.route("/works")
    def works_index(req: Request) -> Response:
        wf = parse_work_filter_from_request(req)
        result = archive_db.search_works(wf)
        heading = "Works"
        if wf.query:
            heading = f"Search Results for '{wf.query}'"
        return render(
            req,
            "works_index.html",
            heading=heading,
            subheading="All permanently archived works from your AO3 Marked for Later",
            filter_action="/works",
            wf=wf,
            result=result,
        )

    @web.route("/tags/<path:encoded_tag>")
    @web.route("/tags/<path:encoded_tag>/works")
    def tag_works(req: Request, encoded_tag: str) -> Response:
        tag_name = decode_ao3_tag(encoded_tag)
        wf = parse_work_filter_from_request(req, tag_name=tag_name)
        result = archive_db.search_works(wf)
        action_url = f"/tags/{encode_ao3_tag(tag_name)}/works"
        return render(
            req,
            "works_index.html",
            heading=tag_name,
            subheading="Works tagged in your local archive",
            filter_action=action_url,
            primary_tag=tag_name,
            wf=wf,
            result=result,
        )

    @web.route("/users/<author>/works")
    @web.route("/users/<author>/pseuds/<pseud>/works")
    @web.route("/users/<author>")
    def author_works(req: Request, author: str, pseud: str = "") -> Response:
        target = pseud or author
        wf = parse_work_filter_from_request(req, author=target)
        result = archive_db.search_works(wf)
        display = f"{pseud} ({author})" if pseud and pseud != author else author
        return render(
            req,
            "works_index.html",
            heading=f"Works by {display}",
            subheading=f"Archived works by {display}",
            filter_action=f"/users/{quote(author)}/works",
            wf=wf,
            result=result,
        )

    @web.route("/series/<int:series_id>")
    def series_detail(req: Request, series_id: str) -> Response:
        series = archive_db.get_series(int(series_id))
        if not series:
            return error_view(req, 404, f"Series #{series_id} is not in your local archive.")
        return render(req, "series_detail.html", series=series)

    @web.route("/series/<int:series_id>/sync", methods=("POST",))
    def series_sync_all(req: Request, series_id: str) -> Response:
        sid = int(series_id)
        next_url = req.form.get("next", f"/series/{sid}")
        if not next_url.startswith("/"):
            next_url = f"/series/{sid}"
        try:
            info = sync_mgr.queue_series_works(sid)
            if info["queued_count"] > 0:
                return redirect_with_flash(
                    next_url,
                    f"Queued {info['queued_count']} missing/updated part(s) of Series #{sid} into Catch-Up sync "
                    f"({info['already_archived']} of {info['total_in_series']} already archived).",
                )
            return redirect_with_flash(
                next_url,
                f"All {info['total_in_series']} part(s) of Series #{sid} are already archived locally!",
            )
        except Exception as exc:
            return redirect_with_flash(
                next_url,
                f"Could not sync series #{sid} from AO3: {exc}",
                kind="caution",
            )

    @web.route("/works/search")
    def works_search(req: Request) -> Response:
        has_params = bool(req.query_string)
        wf = parse_work_filter_from_request(req)
        result = archive_db.search_works(wf) if has_params else None
        top_fandoms = archive_db.get_top_fandoms(limit=30)
        return render(
            req,
            "search.html",
            wf=wf,
            has_params=has_params,
            result=result,
            top_fandoms=top_fandoms,
        )

    # ------------------------------------------------------------------
    # Readings (My History & Marked for Later) & Bookmarks
    # ------------------------------------------------------------------
    @web.route("/readings")
    def readings_view(req: Request) -> Response:
        show = req.args.get("show", "to-read")
        source = req.args.get("source", "local")
        if show == "to-read":
            if source == "ao3":
                wf = parse_work_filter_from_request(req, only_on_ao3_to_read=True)
                heading = "Marked for Later (Currently on AO3)"
            else:
                wf = parse_work_filter_from_request(req, only_to_read_local=True)
                heading = "Marked for Later"
        else:
            wf = parse_work_filter_from_request(req, only_history=True)
            heading = "My Reading History"

        result = archive_db.search_works(wf)
        return render(
            req,
            "readings.html",
            show=show,
            source=source,
            heading=heading,
            wf=wf,
            result=result,
        )

    @web.route("/bookmarks")
    def bookmarks_view(req: Request) -> Response:
        wf = parse_work_filter_from_request(req, only_bookmarked=True)
        result = archive_db.search_works(wf)
        return render(
            req,
            "bookmarks.html",
            heading="Bookmarks",
            filter_action="/bookmarks",
            wf=wf,
            result=result,
        )

    # ------------------------------------------------------------------
    # Work Reader (Chapter-by-Chapter, Entire Work, Chapter Index)
    # ------------------------------------------------------------------
    def _render_work_reader(
        req: Request,
        work_id: int,
        chapter_ref: int | None = None,
    ) -> Response:
        work = archive_db.get_work(work_id, include_chapters=True)
        if not work:
            return error_view(
                req,
                404,
                f"Work #{work_id} has not been downloaded to your local archive yet.",
            )

        chapters = work.get("chapters") or []
        total_chapters = len(chapters)
        view_full_work = (
            req.args.get("view_full_work", "").lower() in ("true", "1", "yes")
            or total_chapters <= 1
        )

        selected_chapter: dict[str, Any] | None = None
        if not view_full_work and chapters:
            if chapter_ref is not None:
                # Match by chapter_number first (if <= total_chapters), or by ao3_chapter_id
                for ch in chapters:
                    if ch.get("ao3_chapter_id") == chapter_ref:
                        selected_chapter = ch
                        break
                if selected_chapter is None:
                    for ch in chapters:
                        if int(ch["chapter_number"]) == chapter_ref:
                            selected_chapter = ch
                            break
            else:
                q_ch = req.args.get("chapter", "")
                if q_ch.isdigit():
                    q_num = int(q_ch)
                    for ch in chapters:
                        if int(ch["chapter_number"]) == q_num:
                            selected_chapter = ch
                            break
            if selected_chapter is None:
                selected_chapter = chapters[0]

        previous_progress = int(work["reading"].get("last_chapter_number") or 1)
        previous_scroll_pct = float(work["reading"].get("last_scroll_percent") or 0.0)
        current_ch_num = (
            int(selected_chapter["chapter_number"])
            if selected_chapter
            else total_chapters
        )
        current_ao3_cid = (
            selected_chapter.get("ao3_chapter_id") if selected_chapter else None
        )
        saved_scroll_pct = (
            previous_scroll_pct
            if (not view_full_work and current_ch_num == previous_progress)
            else 0.0
        )

        # Record visit & update reading progress
        if req.args.get("track", "1") != "0":
            archive_db.record_reading_visit(
                work_id,
                chapter_number=current_ch_num if not view_full_work else previous_progress,
                ao3_chapter_id=current_ao3_cid,
            )
            work["reading"]["visit_count"] = int(work["reading"]["visit_count"]) + 1

        prev_chapter = None
        next_chapter = None
        next_precache_urls: list[str] = []
        if selected_chapter and not view_full_work:
            for idx, ch in enumerate(chapters):
                if int(ch["chapter_number"]) == current_ch_num:
                    if idx > 0:
                        prev_chapter = chapters[idx - 1]
                    if idx + 1 < len(chapters):
                        next_chapter = chapters[idx + 1]
                    for ahead in chapters[idx + 1 : idx + 4]:
                        next_precache_urls.append(
                            f"/works/{work_id}/chapters/{int(ahead['chapter_number'])}?track=0"
                        )
                    break

        active_words = (
            int(work.get("words") or 0)
            if view_full_work
            else int((selected_chapter or {}).get("words") or work.get("words") or 0)
        )
        reading_minutes = max(1, round(active_words / 225))
        work_completion_pct = (
            100
            if view_full_work or total_chapters <= 1
            else round((current_ch_num / max(1, total_chapters)) * 100)
        )

        return render(
            req,
            "work_detail.html",
            work=work,
            chapters=chapters,
            view_full_work=view_full_work,
            selected_chapter=selected_chapter,
            prev_chapter=prev_chapter,
            next_chapter=next_chapter,
            previous_progress=previous_progress,
            saved_scroll_pct=round(saved_scroll_pct, 1),
            auto_resume_scroll=req.args.get("resume", "") == "1",
            reading_minutes=reading_minutes,
            work_completion_pct=work_completion_pct,
            next_precache_urls=next_precache_urls,
        )

    @web.route("/works/<int:work_id>")
    def work_detail(req: Request, work_id: str) -> Response:
        return _render_work_reader(req, int(work_id))

    @web.route("/works/<int:work_id>/chapters/<int:chapter_ref>")
    def work_chapter_detail(req: Request, work_id: str, chapter_ref: str) -> Response:
        return _render_work_reader(req, int(work_id), int(chapter_ref))

    @web.route("/works/<int:work_id>/navigate")
    def work_chapter_index(req: Request, work_id: str) -> Response:
        work = archive_db.get_work(int(work_id), include_chapters=True)
        if not work:
            return error_view(req, 404, f"Work #{work_id} not found in local archive.")
        return render(req, "chapter_index.html", work=work)

    # ------------------------------------------------------------------
    # Reader Actions (Kudos, Mark as Read/Later, Bookmarks, Refresh, Downloads)
    # ------------------------------------------------------------------
    @web.route("/works/<int:work_id>/kudos", methods=("POST",))
    def work_give_kudos(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        added = archive_db.give_local_kudos(wid)
        msg = (
            "Thank you for leaving kudos! ♥"
            if added
            else "You have already left kudos here. :)"
        )
        return redirect_with_flash(f"/works/{wid}#kudos", msg)

    @web.route("/works/<int:work_id>/mark", methods=("POST",))
    def work_toggle_mark(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        action = req.form.get("mark_action", "read")
        next_url = req.form.get("next", f"/works/{wid}")
        if not next_url.startswith("/"):
            next_url = f"/works/{wid}"
        if action == "later":
            archive_db.toggle_marked_for_later_local(wid, True)
            msg = "Work added to your local Marked for Later list."
        else:
            archive_db.toggle_marked_for_later_local(wid, False)
            msg = "Work marked as read (permanently kept in your local archive)."
        return redirect_with_flash(next_url, msg)

    @web.route("/works/<int:work_id>/reset", methods=("POST",))
    def work_reset_history(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        next_url = req.form.get("next", "/readings?show=history")
        if not next_url.startswith("/") or next_url.startswith(f"/works/{wid}"):
            next_url = "/readings?show=history"
        archive_db.reset_work_reading_data(wid)
        return redirect_with_flash(
            next_url,
            "Removed from reading history and reset all local progress, kudos, and bookmarks for that work (the book itself remains saved in your archive).",
        )

    @web.route("/works/<int:work_id>/bookmark", methods=("POST",))
    def work_save_bookmark(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        if req.form.get("delete") == "1":
            archive_db.delete_bookmark(wid)
            return redirect_with_flash(f"/works/{wid}", "Bookmark deleted.")

        notes = req.form.get("notes", "")
        tags = req.form.get("bookmarker_tags", "")
        is_rec = req.form.get("is_rec", "") in ("1", "true", "on")
        archive_db.save_bookmark(wid, notes=notes, bookmarker_tags=tags, is_rec=is_rec)
        return redirect_with_flash(f"/works/{wid}#bookmark-box", "Bookmark saved!")

    @web.route("/works/<int:work_id>/edit-meta", methods=("POST",))
    def work_edit_imported_meta(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        ok = archive_db.update_imported_work_metadata(
            wid,
            title=req.form.get("title", ""),
            author_name=req.form.get("author_name", ""),
            rating=req.form.get("rating", "Not Rated"),
            fandoms_csv=req.form.get("fandoms", ""),
            freeforms_csv=req.form.get("freeforms", ""),
            summary_text=req.form.get("summary_text", ""),
            is_complete=req.form.get("is_complete", "1") == "1",
        )
        if not ok:
            return redirect_with_flash(
                f"/works/{wid}",
                "Metadata editing is only available for imported EPUB books.",
                kind="caution",
            )
        return redirect_with_flash(f"/works/{wid}", "Book metadata and tags updated!")

    @web.route("/works/<int:work_id>/delete-imported", methods=("POST",))
    def work_delete_imported(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        work = archive_db.get_work(wid, include_chapters=False)
        if not work or work.get("source_type") == "ao3":
            return redirect_with_flash(
                f"/works/{wid}",
                "Only imported EPUB books can be deleted here (AO3 backups are retained permanently).",
                kind="caution",
            )
        archive_db.delete_work(wid)
        return redirect_with_flash(
            "/import",
            f"Deleted imported book '{work['title']}' from your archive.",
        )

    # ------------------------------------------------------------------
    # EPUB Book Import Section (/import)
    # ------------------------------------------------------------------
    @web.route("/import")
    def import_epub_dashboard(req: Request) -> Response:
        wf = parse_work_filter_from_request(req)
        wf.source_type = "epub"
        imported_result = archive_db.search_works(wf)
        top_fandoms = archive_db.get_top_fandoms(limit=35)
        return render(
            req,
            "import_epub.html",
            wf=wf,
            result=imported_result,
            top_fandoms=top_fandoms,
        )

    @web.route("/import/epub", methods=("POST",))
    def import_epub_upload(req: Request) -> Response:
        uploads = [
            u
            for u in req.files.get("epub_files", [])
            if u.data and (u.filename or "").strip()
        ]
        if not uploads:
            return redirect_with_flash(
                "/import",
                "Please select at least one .epub file to import.",
                kind="caution",
            )

        override_fandom = req.form.get("fandom", "").strip()
        override_rating = req.form.get("rating", "").strip()
        extra_tags = req.form.get("extra_tags", "").strip()
        source_note = req.form.get("source_label", "").strip()
        update_existing = req.form.get("update_if_exists", "") in ("1", "true", "on")

        imported_new = 0
        imported_updated = 0
        last_work_id: int | None = None
        last_title = ""
        last_ch = 0
        last_words = 0
        errors: list[str] = []

        for up in uploads:
            try:
                parsed = parse_epub_bytes(
                    up.data,
                    filename=up.filename or "book.epub",
                    override_fandom=override_fandom,
                    override_rating=override_rating,
                    extra_tags=extra_tags,
                    source_label_override=source_note,
                )
                wid, action = archive_db.import_epub_work(
                    parsed, update_if_exists=update_existing
                )
                last_work_id = wid
                last_title = parsed["title"]
                last_ch = parsed["chapters_count"]
                last_words = parsed["words"]
                if action == "inserted":
                    imported_new += 1
                else:
                    imported_updated += 1
            except EPUBImportError as exc:
                errors.append(str(exc))
            except Exception as exc:
                errors.append(f"{up.filename}: {exc}")

        total_ok = imported_new + imported_updated
        if total_ok == 1 and not errors and last_work_id is not None:
            verb = "Updated" if imported_updated else "Imported"
            return redirect_with_flash(
                f"/works/{last_work_id}?track=0",
                f"{verb} '{last_title}' ({last_ch} chapters, {last_words:,} words) from EPUB!",
            )

        if total_ok > 0:
            msg = f"Imported {total_ok} EPUB book(s) ({imported_new} new, {imported_updated} updated)."
            if errors:
                msg += f" {len(errors)} failed: {'; '.join(errors[:3])}"
            return redirect_with_flash(
                "/import", msg, kind="caution" if errors else "notice"
            )

        return redirect_with_flash(
            "/import",
            f"EPUB import failed: {'; '.join(errors[:3])}",
            kind="caution",
        )

    @web.route("/works/<int:work_id>/refresh", methods=("POST",))
    def work_refresh_from_ao3(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        try:
            res = sync_mgr.fetch_single_work(wid)
            w = res["work"]
            return redirect_with_flash(
                f"/works/{wid}",
                f"Refreshed '{w['title']}' from AO3 ({w['chapters_count']} chapters, {w['words']:,} words).",
            )
        except Exception as exc:
            return redirect_with_flash(
                f"/works/{wid}",
                f"Could not refresh from AO3: {exc}",
                kind="caution",
            )

    @web.route("/downloads/<int:work_id>/<path:filename>")
    def download_work_file(req: Request, work_id: str, filename: str) -> Response:
        wid = int(work_id)
        work = archive_db.get_work(wid, include_chapters=True)
        if not work:
            return error_view(req, 404, f"Work #{wid} not found.")

        slug = work_filename_slug(work["title"], wid)
        lower_name = filename.lower()
        if lower_name.endswith(".epub"):
            epub_bytes = generate_epub(work, ao3_base_url=cfg.ao3_base_url)
            return Response(
                body=epub_bytes,
                status=200,
                content_type="application/epub+zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{slug}.epub"'
                },
            )
        if lower_name.endswith(".html"):
            html_bytes = generate_standalone_html(work, ao3_base_url=cfg.ao3_base_url)
            return Response(
                body=html_bytes,
                status=200,
                content_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{slug}.html"'
                },
            )
        return error_view(req, 400, "Unsupported download format (choose EPUB or HTML).")

    # ------------------------------------------------------------------
    # Sync Dashboard, Credentials/Settings, & Skin Switcher
    # ------------------------------------------------------------------
    @web.route("/sync")
    @web.route("/settings")
    def sync_dashboard(req: Request) -> Response:
        eff_creds = sync_mgr.get_effective_credentials()
        recent_runs = archive_db.get_recent_sync_runs(limit=15)
        return render(
            req,
            "sync_settings.html",
            eff_creds=eff_creds,
            recent_runs=recent_runs,
        )

    @web.route("/sync/start", methods=("POST",))
    def sync_start_action(req: Request) -> Response:
        force = req.form.get("force_refresh_all", "") in ("1", "true", "on")
        mode = req.form.get("sync_mode", "configured")
        max_dl: int | None = None
        if mode == "one":
            max_dl = 1
        elif mode == "all":
            max_dl = 0
        started = sync_mgr.trigger_async_sync(
            trigger_source="manual",
            force_refresh_all=force,
            max_downloads=max_dl,
        )
        if started:
            return redirect_with_flash(
                "/sync",
                "Started syncing your AO3 Marked for Later list in the background.",
            )
        return redirect_with_flash(
            "/sync",
            "A sync is already running — watch the live progress below.",
            kind="caution",
        )

    @web.route("/sync/fetch-work", methods=("POST",))
    def sync_fetch_single(req: Request) -> Response:
        raw_input = req.form.get("work_url_or_id", "").strip()
        wid = extract_work_id(raw_input)
        if not wid:
            return redirect_with_flash(
                "/sync",
                "Please enter a valid AO3 Work URL (https://archiveofourown.org/works/12345) or numeric Work ID.",
                kind="caution",
            )
        try:
            res = sync_mgr.fetch_single_work(wid)
            w = res["work"]
            return redirect_with_flash(
                f"/works/{wid}",
                f"Downloaded '{w['title']}' ({w['chapters_count']} ch, {w['words']:,} words) into your local archive!",
            )
        except Exception as exc:
            return redirect_with_flash(
                "/sync",
                f"Failed to download work #{wid}: {exc}",
                kind="caution",
            )

    @web.route("/sync/settings", methods=("POST",))
    def sync_save_settings(req: Request) -> Response:
        updates: dict[str, str] = {}
        username = req.form.get("ao3_username", "").strip()
        password = req.form.get("ao3_password", "")
        session_cookie = req.form.get("ao3_session_cookie", "").strip()
        clear_cookie = req.form.get("clear_session_cookie", "") == "1"
        interval = req.form.get("sync_interval_minutes", "").strip()
        catchup = req.form.get("catchup_interval_seconds", "").strip()
        max_dl = req.form.get("max_downloads_per_sync", "").strip()
        wip_cooldown = req.form.get("wip_check_cooldown_hours", "").strip()
        delay = req.form.get("request_delay_seconds", "").strip()
        check_wips = "true" if req.form.get("check_wips_on_sync") else "false"
        default_skin = req.form.get("default_skin", "default").strip()
        default_font = req.form.get("default_font", "").strip()
        default_font_size_raw = req.form.get("default_font_size", "").strip()
        default_line_height_raw = req.form.get("default_line_height", "").strip()
        default_para_spacing_raw = req.form.get("default_para_spacing", "").strip()

        if username:
            updates["ao3_username"] = username
        # Only overwrite password if non-empty so user can update interval without re-typing password
        if password:
            updates["ao3_password"] = password
        if clear_cookie:
            updates["ao3_session_cookie"] = ""
        elif session_cookie:
            updates["ao3_session_cookie"] = session_cookie

        if interval.isdigit():
            updates["sync_interval_minutes"] = interval
        if catchup.isdigit():
            updates["catchup_interval_seconds"] = str(max(30, int(catchup)))
        if max_dl.isdigit():
            updates["max_downloads_per_sync"] = max_dl
        if wip_cooldown.isdigit():
            updates["wip_check_cooldown_hours"] = wip_cooldown
        if delay:
            try:
                val = max(0.5, float(delay))
                updates["request_delay_seconds"] = f"{val:.1f}"
            except ValueError:
                pass
        updates["check_wips_on_sync"] = check_wips
        if default_skin in AVAILABLE_SKINS:
            updates["default_skin"] = default_skin
        if default_font in AVAILABLE_FONTS:
            updates["default_font"] = default_font

        saved_font_size: int | None = None
        if default_font_size_raw:
            try:
                saved_font_size = max(
                    MIN_FONT_SIZE_PX,
                    min(MAX_FONT_SIZE_PX, int(float(default_font_size_raw))),
                )
                updates["default_font_size"] = str(saved_font_size)
            except ValueError:
                pass

        saved_line_height: str | None = None
        if default_line_height_raw:
            try:
                lh_val = round(
                    max(MIN_LINE_HEIGHT, min(MAX_LINE_HEIGHT, float(default_line_height_raw))),
                    2,
                )
                saved_line_height = f"{lh_val:.2f}"
                updates["default_line_height"] = saved_line_height
            except ValueError:
                pass

        saved_para_spacing: str | None = None
        if default_para_spacing_raw:
            try:
                ps_val = round(
                    max(MIN_PARA_SPACING, min(MAX_PARA_SPACING, float(default_para_spacing_raw))),
                    2,
                )
                saved_para_spacing = f"{ps_val:.2f}"
                updates["default_para_spacing"] = saved_para_spacing
            except ValueError:
                pass

        archive_db.set_settings(updates)
        resp = redirect_with_flash("/sync", "Settings saved.")
        if default_skin in AVAILABLE_SKINS:
            resp.set_cookie("ao3_skin", default_skin)
        if default_font in AVAILABLE_FONTS:
            resp.set_cookie("ao3_font", default_font)
        if saved_font_size is not None:
            resp.set_cookie("ao3_font_size", str(saved_font_size))
        if saved_line_height is not None:
            resp.set_cookie("ao3_line_height", saved_line_height)
        if saved_para_spacing is not None:
            resp.set_cookie("ao3_para_spacing", saved_para_spacing)
        return resp

    @web.route("/sync/backup.sqlite3")
    def download_sqlite_backup(req: Request) -> Response:
        snapshot = archive_db.export_online_backup_bytes()
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return Response(
            body=snapshot,
            status=200,
            content_type="application/vnd.sqlite3",
            headers={
                "Content-Disposition": f'attachment; filename="ao3-archive-backup-{stamp}.sqlite3"'
            },
        )

    @web.route("/api/works/<int:work_id>/progress", methods=("POST",))
    def api_save_scroll_progress(req: Request, work_id: str) -> Response:
        wid = int(work_id)
        ch_num = 1
        pct = 0.0
        try:
            if req.body and (
                "json" in (req.environ.get("CONTENT_TYPE") or "").lower()
                or req.body.lstrip().startswith(b"{")
            ):
                payload = json.loads(req.body.decode("utf-8", errors="replace"))
                ch_num = int(payload.get("chapter_number") or 1)
                pct = float(payload.get("scroll_percent") or 0.0)
            else:
                ch_num = int(req.form.get("chapter_number", "1") or 1)
                pct = float(req.form.get("scroll_percent", "0") or 0.0)
        except Exception:
            return json_response({"ok": False}, status=400)

        archive_db.update_scroll_progress(wid, ch_num, pct)
        return json_response({"ok": True, "chapter_number": ch_num, "scroll_percent": round(pct, 1)})

    @web.route("/manifest.webmanifest")
    def pwa_manifest(req: Request) -> Response:
        manifest = {
            "name": "Archive of Our Own [Local Archive]",
            "short_name": "AO3 Backup",
            "description": "Personal offline-capable AO3 Marked for Later archive and reader.",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#121212",
            "theme_color": "#990000",
            "icons": [
                {
                    "src": "/static/favicon.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any",
                }
            ],
        }
        return Response(
            body=json.dumps(manifest, indent=2),
            status=200,
            content_type="application/manifest+json; charset=utf-8",
        )

    @web.route("/sw.js")
    def pwa_service_worker(req: Request) -> Response:
        sw_code = f"""const CACHE_NAME = 'ao3-pwa-{static_v}';
const CORE_ASSETS = [
  '/',
  '/static/css/ao3.css?v={static_v}',
  '/static/css/skin-reversi.css?v={static_v}',
  '/static/css/skin-sepia.css?v={static_v}',
  '/static/css/skin-oled.css?v={static_v}',
  '/static/css/skin-snow_blue.css?v={static_v}',
  '/static/css/skin-low_vision.css?v={static_v}',
  '/static/fonts/OpenDyslexic-Regular.woff2',
  '/static/fonts/OpenDyslexic-Italic.woff2',
  '/static/fonts/OpenDyslexic-Bold.woff2',
  '/static/fonts/OpenDyslexic-BoldItalic.woff2',
  '/static/favicon.svg'
];

self.addEventListener('install', (event) => {{
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(CORE_ASSETS)).then(() => self.skipWaiting())
  );
}});

self.addEventListener('activate', (event) => {{
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k.startsWith('ao3-pwa-') && k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
}});

self.addEventListener('message', (event) => {{
  const data = event.data || {{}};
  if (data.type === 'PRECACHE_URLS' && Array.isArray(data.urls)) {{
    caches.open(CACHE_NAME).then((cache) => {{
      data.urls.forEach((u) => {{
        fetch(u, {{ credentials: 'same-origin' }}).then((resp) => {{
          if (resp && resp.ok) {{
            const cleanUrl = u.replace(/[?&]track=0(&|$)/, (m, p1) => p1 ? '?' : '').replace(/[?&]$/, '');
            cache.put(cleanUrl || u, resp);
          }}
        }}).catch(() => {{}});
      }});
    }});
  }}
}});

self.addEventListener('fetch', (event) => {{
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/downloads/') || url.pathname.endsWith('.sqlite3')) return;

  if (url.pathname.startsWith('/static/')) {{
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req).then((resp) => {{
        if (resp && resp.ok) {{
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, copy));
        }}
        return resp;
      }}))
    );
    return;
  }}

  // Network-first for HTML pages so live updates always show immediately, falling back to cache offline
  event.respondWith(
    fetch(req).then((resp) => {{
      if (resp && resp.ok) {{
        const copy = resp.clone();
        caches.open(CACHE_NAME).then((c) => c.put(req, copy));
      }}
      return resp;
    }}).catch(() => caches.match(req))
  );
}});
"""
        return Response(
            body=sw_code,
            status=200,
            content_type="application/javascript; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": "/",
            },
        )

    @web.route("/api/sync/status")
    def api_sync_status(req: Request) -> Response:
        return json_response(
            {
                "sync": sync_mgr.get_status(),
                "stats": archive_db.get_archive_stats(),
            }
        )

    @web.route("/favicon.ico")
    def favicon_ico(req: Request) -> Response:
        svg_path = STATIC_DIR / "favicon.svg"
        return Response(
            body=svg_path.read_bytes(),
            status=200,
            content_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=604800"},
        )

    @web.route("/healthz")
    def healthcheck(req: Request) -> Response:
        stats = archive_db.get_archive_stats()
        return json_response(
            {
                "status": "ok",
                "works_count": stats["works_count"],
                "sync_running": sync_mgr.get_status()["is_running"],
            }
        )

    @web.route("/skin", methods=("POST", "GET"))
    def switch_skin(req: Request) -> Response:
        skin = (
            req.form.get("skin", "")
            if req.method == "POST"
            else req.args.get("skin", "")
        )
        next_url = (
            req.form.get("next", "")
            if req.method == "POST"
            else req.args.get("next", "")
        ) or req.headers.get("Referer", "/")
        # Keep redirect path local
        if next_url.startswith("http"):
            from urllib.parse import urlparse

            parsed = urlparse(next_url)
            next_url = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        if not next_url.startswith("/"):
            next_url = "/"

        resp = redirect(next_url)
        if skin in AVAILABLE_SKINS:
            resp.set_cookie("ao3_skin", skin)
        return resp

    return web
