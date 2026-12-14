"""Authenticated AO3 HTTP client with session cookie persistence and polite rate-limiting."""

from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from ao3_archive.parser import (
    ChapterIndexEntry,
    MarkedWorkStub,
    extract_authenticity_token,
    is_logged_in_html,
    parse_chapter_index_entries,
    parse_chapter_index_html,
    parse_marked_for_later_page,
    parse_series_page,
    parse_work_html,
)

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
)


class AO3AuthError(RuntimeError):
    """Raised when AO3 login or authenticated session validation fails."""


class AO3RateLimitError(RuntimeError):
    """Raised when AO3 keeps returning 429 after all retries; callers should stop and try later."""


class AO3Client:
    """Manages AO3 login, cookie persistence, polite delays, and Marked-for-Later/Work downloads."""

    def __init__(
        self,
        *,
        base_url: str = "https://archiveofourown.org",
        username: str = "",
        password: str = "",
        session_cookie: str = "",
        cookie_path: Path | None = None,
        request_delay: float = 5.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.username = username.strip()
        self.password = password
        self.session_cookie = session_cookie.strip()
        self.cookie_path = cookie_path
        self.request_delay = max(0.0, float(request_delay))
        self._last_request_ts = 0.0
        self._extra_cooldown_s = 0.0

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        # Ensure adult works never stop on the adult-content warning interstitial
        self.session.cookies.set("view_adult", "true", domain="archiveofourown.org")
        self.session.cookies.set("accepted_tos", "20180523", domain="archiveofourown.org")

        self._load_persisted_cookies()
        if self.session_cookie:
            self.session.cookies.set(
                "_otwarchive_session",
                self.session_cookie,
                domain="archiveofourown.org",
            )

    def _load_persisted_cookies(self) -> None:
        if not self.cookie_path or not self.cookie_path.is_file():
            return
        try:
            data = json.loads(self.cookie_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    self.session.cookies.set(str(k), str(v), domain="archiveofourown.org")
        except Exception as exc:
            logger.warning("Could not load saved AO3 cookies: %s", exc)

    def _save_persisted_cookies(self) -> None:
        if not self.cookie_path:
            return
        try:
            self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
            cookies_dict = requests.utils.dict_from_cookiejar(self.session.cookies)
            self.cookie_path.write_text(
                json.dumps(cookies_dict, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning("Could not save AO3 cookies: %s", exc)

    def _reset_connection_pool(self) -> None:
        """
        Close pooled HTTP keep-alive sockets while keeping cookies and headers intact.
        Prevents ConnectionResetError(104) on stale sockets after multi-megabyte work transfers.
        """
        try:
            for prefix in ("https://", "http://"):
                old = self.session.adapters.get(prefix)
                if old is not None:
                    old.close()
                self.session.mount(prefix, HTTPAdapter(pool_connections=4, pool_maxsize=4))
        except Exception as exc:
            logger.debug("Connection pool reset warning: %s", exc)

    def _polite_sleep(self) -> None:
        if self.request_delay <= 0 and self._extra_cooldown_s <= 0:
            return
        jitter = random.uniform(0.4, 2.0) if self.request_delay > 0 else 0.0
        target_gap = self.request_delay + self._extra_cooldown_s + jitter
        self._extra_cooldown_s = 0.0
        elapsed = time.monotonic() - self._last_request_ts
        if self._last_request_ts > 0 and elapsed < target_gap:
            time.sleep(target_gap - elapsed)

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        max_retries: int = 5,
        **kwargs: Any,
    ) -> requests.Response:
        url = (
            path_or_url
            if path_or_url.startswith("http")
            else f"{self.base_url}/{path_or_url.lstrip('/')}"
        )
        # (connect timeout, read timeout) - AO3's uncached per-user pages can be slow under load
        kwargs.setdefault("timeout", (15, 90))

        for attempt in range(1, max_retries + 1):
            self._polite_sleep()
            self._last_request_ts = time.monotonic()
            try:
                resp = self.session.request(method, url, **kwargs)
            except (
                requests.Timeout,
                requests.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
            ) as exc:
                self._reset_connection_pool()
                if attempt >= max_retries:
                    raise RuntimeError(
                        f"AO3 did not respond after {attempt} attempts ({exc.__class__.__name__}). "
                        "AO3 may be under heavy load - try again later."
                    ) from exc
                wait_s = min(20 * attempt, 120)
                logger.warning(
                    "AO3 request to %s failed (%s); retrying in %ss (%d/%d)...",
                    url,
                    exc.__class__.__name__,
                    wait_s,
                    attempt,
                    max_retries,
                )
                time.sleep(wait_s)
                continue

            if resp.status_code in (502, 503, 504, 525):
                if attempt >= max_retries:
                    return resp
                wait_s = min(20 * attempt, 120)
                logger.warning(
                    "AO3 returned HTTP %s on %s; retrying in %ss (%d/%d)...",
                    resp.status_code,
                    url,
                    wait_s,
                    attempt,
                    max_retries,
                )
                time.sleep(wait_s)
                continue

            if resp.status_code == 429 or (
                resp.status_code == 200 and resp.text.strip() == "Retry later"
            ):
                try:
                    retry_after = int(resp.headers.get("Retry-After") or (30 * attempt))
                except ValueError:
                    retry_after = 30 * attempt
                retry_after = min(max(retry_after, 10), 300)
                if attempt >= max_retries:
                    raise AO3RateLimitError(
                        f"AO3 is rate-limiting this IP (HTTP 429 after {attempt} tries)."
                    )
                logger.warning(
                    "AO3 returned 429 Retry-After=%ss on %s; waiting before retry %d/%d...",
                    retry_after,
                    url,
                    attempt,
                    max_retries,
                )
                time.sleep(retry_after)
                continue

            # After large multi-chapter transfers (>500 KB), recycle keep-alive sockets
            # and add extra cooldown after mega-fics (>1.5 MB) so AO3 cost limits recover.
            body_len = len(resp.content)
            if body_len > 500_000:
                self._reset_connection_pool()
            if body_len > 1_500_000 and self.request_delay > 0:
                self._extra_cooldown_s = max(self._extra_cooldown_s, 10.0)

            return resp

        raise RuntimeError(f"Failed to fetch {url}")

    def _has_session_cookies(self) -> bool:
        names = {c.name for c in self.session.cookies}
        return bool(names & {"_otwarchive_session", "remember_user_token", "user_credentials"})

    def ensure_logged_in(self) -> requests.Response | None:
        """
        Verify current session is logged into AO3; otherwise perform CSRF login.
        Returns the already-fetched Marked for Later page 1 response when the saved session was valid
        (so callers can reuse it instead of requesting it again), else None.
        """
        if not self.username:
            raise AO3AuthError(
                "AO3 username is not configured. Set AO3_USERNAME in .env, config.py, or Sync & Settings."
            )

        # Only probe with saved cookies; with no session there's no point (it would just redirect to login)
        if self._has_session_cookies():
            probe_path = f"/users/{quote(self.username)}/readings?show=to-read&page=1"
            probe_resp = self._request("GET", probe_path, allow_redirects=True)
            if (
                probe_resp.status_code == 200
                and "/users/login" not in probe_resp.url
                and is_logged_in_html(probe_resp.text)
            ):
                self._save_persisted_cookies()
                return probe_resp

        if not self.password:
            if self.session_cookie:
                raise AO3AuthError(
                    "Provided AO3_SESSION_COOKIE is expired or invalid, and no AO3_PASSWORD is set."
                )
            raise AO3AuthError(
                "AO3 password is not configured. Set AO3_PASSWORD in .env, config.py, or Sync & Settings."
            )

        login_get = self._request("GET", "/users/login")
        if login_get.status_code != 200:
            raise AO3AuthError(
                f"AO3 login page returned HTTP {login_get.status_code}. Check if AO3 is down or blocking requests."
            )

        token = extract_authenticity_token(login_get.text)
        if not token:
            raise AO3AuthError(
                "Could not find CSRF authenticity_token on AO3 login page (possible maintenance or shield block)."
            )

        payload = {
            "utf8": "✓",
            "authenticity_token": token,
            "user[login]": self.username,
            "user[password]": self.password,
            "user[remember_me]": "1",
            "commit": "Log in",
        }
        login_post = self._request(
            "POST",
            "/users/login",
            data=payload,
            headers={"Referer": f"{self.base_url}/users/login"},
            allow_redirects=True,
        )

        if not is_logged_in_html(login_post.text):
            raise AO3AuthError(
                "AO3 login failed. Double-check your AO3 username & password (or supply AO3_SESSION_COOKIE if AO3 blocked password login)."
            )

        self._save_persisted_cookies()
        return None

    def fetch_marked_for_later(
        self, max_pages: int = 100
    ) -> tuple[list[MarkedWorkStub], int]:
        """
        Walk all pages of /users/<username>/readings?show=to-read and return all work stubs.
        Returns (valid_work_stubs, deleted_works_skipped).
        """
        first_page_resp = self.ensure_logged_in()
        all_stubs: list[MarkedWorkStub] = []
        seen_ids: set[int] = set()
        deleted_count = 0

        for page in range(1, max_pages + 1):
            if page == 1 and first_page_resp is not None:
                resp = first_page_resp
            else:
                path = f"/users/{quote(self.username)}/readings?show=to-read&page={page}"
                resp = self._request("GET", path, allow_redirects=True)
            if "/users/login" in resp.url or resp.status_code in (401, 403):
                raise AO3AuthError(
                    "Redirected to login when reading Marked for Later; check that AO3_USERNAME matches the logged-in account."
                )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Marked for Later page {page} returned HTTP {resp.status_code}"
                )

            page_stubs, has_next, _ = parse_marked_for_later_page(resp.text)
            for stub in page_stubs:
                if stub.is_deleted:
                    deleted_count += 1
                    continue
                if stub.work_id and stub.work_id not in seen_ids:
                    seen_ids.add(stub.work_id)
                    all_stubs.append(stub)

            if not has_next or not page_stubs:
                break

        return all_stubs, deleted_count

    def fetch_series_stubs(
        self, series_id: int, max_pages: int = 25
    ) -> list[MarkedWorkStub]:
        """Walk /series/<series_id> on AO3 and return all work stubs belonging to that series."""
        all_stubs: list[MarkedWorkStub] = []
        seen_ids: set[int] = set()
        for page in range(1, max_pages + 1):
            path = f"/series/{int(series_id)}?page={page}"
            resp = self._request("GET", path, allow_redirects=True)
            if (
                "/users/login" in resp.url or "registered users of the Archive" in resp.text
            ) and (self.username and (self.password or self.session_cookie)):
                self.ensure_logged_in()
                resp = self._request("GET", path, allow_redirects=True)

            if resp.status_code == 404:
                raise LookupError(f"Series #{series_id} returned 404 Not Found on AO3.")
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Failed to fetch series #{series_id} page {page}: HTTP {resp.status_code}"
                )

            page_stubs, has_next, _ = parse_series_page(resp.text)
            for stub in page_stubs:
                if not stub.is_deleted and stub.work_id and stub.work_id not in seen_ids:
                    seen_ids.add(stub.work_id)
                    all_stubs.append(stub)
            if not has_next or not page_stubs:
                break
        return all_stubs

    def fetch_work(self, work_id: int) -> dict[str, Any]:
        """Download and parse a full AO3 work (all chapters, tags, series, workskin)."""
        path = f"/works/{int(work_id)}?view_full_work=true&view_adult=true"
        resp = self._request("GET", path, allow_redirects=True)

        # If restricted work redirected to login and credentials exist, log in once and retry
        if (
            "/users/login" in resp.url or "registered users of the Archive" in resp.text
        ) and (self.username and (self.password or self.session_cookie)):
            self.ensure_logged_in()
            resp = self._request("GET", path, allow_redirects=True)

        if resp.status_code == 404:
            raise LookupError(f"Work {work_id} returned 404 Not Found on AO3 (may have been deleted).")
        if resp.status_code != 200:
            raise RuntimeError(
                f"Failed to download work {work_id}: HTTP {resp.status_code}"
            )

        return parse_work_html(resp.text, int(work_id))

    def fetch_chapter_index_entries(self, work_id: int) -> list[ChapterIndexEntry]:
        """
        Fetch /works/<id>/navigate (~20 KB even for 300-chapter fics) and return ordered chapter entries.
        """
        path = f"/works/{int(work_id)}/navigate"
        resp = self._request("GET", path, allow_redirects=True)
        if (
            "/users/login" in resp.url or "registered users of the Archive" in resp.text
        ) and (self.username and (self.password or self.session_cookie)):
            self.ensure_logged_in()
            resp = self._request("GET", path, allow_redirects=True)

        if resp.status_code == 404:
            raise LookupError(f"Work {work_id} returned 404 Not Found on AO3.")
        if resp.status_code != 200:
            raise RuntimeError(
                f"Failed to check chapter index for work {work_id}: HTTP {resp.status_code}"
            )
        return parse_chapter_index_entries(resp.text)

    def check_work_chapter_index(self, work_id: int) -> tuple[int, str]:
        """
        Lightweight WIP check via /works/<id>/navigate (~20 KB even for 300-chapter fics).
        Returns (chapter_count, latest_chapter_iso_date).
        """
        entries = self.fetch_chapter_index_entries(work_id)
        if not entries:
            return 0, ""
        dates = [e.published_at for e in entries if e.published_at]
        return len(entries), (max(dates) if dates else "")

    def fetch_single_chapter(
        self,
        work_id: int,
        ao3_chapter_id: int,
        expected_chapter_number: int,
        published_at: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """
        Download a single chapter page (/works/<id>/chapters/<cid>?view_adult=true) — ~35 KB
        instead of re-downloading multi-megabyte full works when a WIP adds a new chapter.
        Returns (work_level_meta_dict, parsed_chapter_dict).
        """
        path = f"/works/{int(work_id)}/chapters/{int(ao3_chapter_id)}?view_adult=true"
        resp = self._request("GET", path, allow_redirects=True)
        if (
            "/users/login" in resp.url or "registered users of the Archive" in resp.text
        ) and (self.username and (self.password or self.session_cookie)):
            self.ensure_logged_in()
            resp = self._request("GET", path, allow_redirects=True)

        if resp.status_code == 404:
            raise LookupError(
                f"Chapter {ao3_chapter_id} of work {work_id} returned 404 Not Found on AO3."
            )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Failed to download chapter {ao3_chapter_id} of work {work_id}: HTTP {resp.status_code}"
            )

        parsed = parse_work_html(resp.text, int(work_id))
        chapters = parsed.get("chapters") or []
        if not chapters:
            raise ValueError(f"No chapter content found on chapter {ao3_chapter_id} of work {work_id}.")
        ch = dict(chapters[0])
        ch["chapter_number"] = int(expected_chapter_number)
        ch["ao3_chapter_id"] = int(ao3_chapter_id)
        if published_at:
            ch["published_at"] = published_at
        return parsed, ch
