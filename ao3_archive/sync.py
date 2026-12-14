"""Sync manager and adaptive two-speed background scheduler for AO3 Marked for Later & WIP updates."""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ao3_archive.ao3_client import AO3Client, AO3RateLimitError
from ao3_archive.db import ArchiveDB, utc_now_iso
from ao3_archive.parser import ChapterIndexEntry
from config import Config

logger = logging.getLogger(__name__)

_WORK_URL_ID_RE = re.compile(r"(?:works/|^\s*)(\d+)\b")
_MAX_DELTA_CHAPTERS = 12


def extract_work_id(raw_input: str) -> int | None:
    m = _WORK_URL_ID_RE.search(raw_input.strip())
    return int(m.group(1)) if m else None


@dataclass
class PendingWorkItem:
    work_id: int
    reason: str
    visited_text: str = ""
    est_words: int = 0
    stub_chapters: int = 0


class SyncManager:
    """Coordinates manual and adaptive scheduled syncs without overlapping runs."""

    def __init__(
        self,
        config: Config,
        db: ArchiveDB,
        client_factory: Callable[[Config, ArchiveDB], AO3Client] | None = None,
    ):
        self.config = config
        self.db = db
        self._client_factory = client_factory or self._default_client_factory
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None

        self._recent_failures: dict[int, int] = {}
        self._cached_pending_queue: list[PendingWorkItem] = []
        self._last_list_scan_ts: float = 0.0
        self._last_found_on_to_read: int = 0
        self._last_rate_limited: bool = False
        self._last_downloaded_words: int = 0

        self._state_lock = threading.Lock()
        self._state: dict[str, Any] = {
            "is_running": False,
            "phase": "idle",
            "scheduler_mode": "Idle",
            "pending_queue_count": 0,
            "progress_current": 0,
            "progress_total": 0,
            "current_item": "",
            "logs": [],
            "last_finished_at": "",
            "last_status": "idle",
            "next_scheduled_at": "",
        }

    def get_effective_credentials(self) -> dict[str, Any]:
        """Resolve credentials & sync options combining config/.env with optional DB settings."""
        db_settings = self.db.get_settings()
        username = (
            db_settings.get("ao3_username", "").strip() or self.config.ao3_username
        )
        password = db_settings.get("ao3_password", "") or self.config.ao3_password
        session_cookie = (
            db_settings.get("ao3_session_cookie", "").strip()
            or self.config.ao3_session_cookie
        )
        interval_str = db_settings.get("sync_interval_minutes", "").strip()
        interval_minutes = (
            int(interval_str)
            if interval_str.isdigit()
            else self.config.sync_interval_minutes
        )
        catchup_str = db_settings.get("catchup_interval_seconds", "").strip()
        catchup_seconds = (
            int(catchup_str)
            if catchup_str.isdigit()
            else self.config.catchup_interval_seconds
        )
        max_dl_str = db_settings.get("max_downloads_per_sync", "").strip()
        max_downloads_per_sync = (
            int(max_dl_str)
            if max_dl_str.isdigit()
            else self.config.max_downloads_per_sync
        )
        wip_cd_str = db_settings.get("wip_check_cooldown_hours", "").strip()
        wip_cooldown_hours = (
            int(wip_cd_str)
            if wip_cd_str.isdigit()
            else self.config.wip_check_cooldown_hours
        )
        check_wips_raw = db_settings.get("check_wips_on_sync", "")
        check_wips = (
            check_wips_raw.lower() in ("1", "true", "yes", "on")
            if check_wips_raw
            else self.config.check_wips_on_sync
        )
        delay_raw = db_settings.get("request_delay_seconds", "").strip()
        try:
            request_delay = (
                float(delay_raw) if delay_raw else self.config.request_delay_seconds
            )
        except ValueError:
            request_delay = self.config.request_delay_seconds

        return {
            "username": username,
            "password": password,
            "session_cookie": session_cookie,
            "has_password": bool(password),
            "has_session_cookie": bool(session_cookie),
            "credentials_source": (
                "Web Settings (Database)"
                if db_settings.get("ao3_username") or db_settings.get("ao3_password")
                else (".env / config.py" if username else "Not configured")
            ),
            "sync_interval_minutes": interval_minutes,
            "catchup_interval_seconds": max(30, catchup_seconds),
            "max_downloads_per_sync": max_downloads_per_sync,
            "wip_check_cooldown_hours": wip_cooldown_hours,
            "check_wips_on_sync": check_wips,
            "request_delay_seconds": request_delay,
        }

    def _default_client_factory(self, config: Config, db: ArchiveDB) -> AO3Client:
        eff = self.get_effective_credentials()
        return AO3Client(
            base_url=config.ao3_base_url,
            username=eff["username"],
            password=eff["password"],
            session_cookie=eff["session_cookie"],
            cookie_path=config.cookie_path,
            request_delay=eff["request_delay_seconds"],
        )

    def _append_log(self, msg: str) -> None:
        stamp = utc_now_iso()[11:19]
        entry = f"[{stamp}] {msg}"
        logger.info(msg)
        with self._state_lock:
            logs = list(self._state["logs"])
            logs.append(entry)
            if len(logs) > 200:
                logs = logs[-200:]
            self._state["logs"] = logs

    def _update_state(self, **kwargs: Any) -> None:
        with self._state_lock:
            self._state.update(kwargs)

    def get_status(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._state, logs=list(self._state["logs"]))

    def _order_queue(self, items: list[PendingWorkItem]) -> list[PendingWorkItem]:
        """
        Order pending downloads:
        1) Healthy works ahead of works that recently errored (failure rotation).
        2) Smaller word-count works before million-word mega-fics (quick wins first).
        3) Original Marked-for-Later order as tie-breaker.
        """
        if len(items) <= 1:
            return list(items)
        return [
            item
            for _, item in sorted(
                enumerate(items),
                key=lambda pair: (
                    self._recent_failures.get(pair[1].work_id, 0),
                    pair[1].est_words if pair[1].est_words > 0 else 0,
                    pair[0],
                ),
            )
        ]

    # ------------------------------------------------------------------
    # Incremental Chapter-Delta Sync Helper (for multi-chapter WIPs)
    # ------------------------------------------------------------------
    def _try_incremental_delta_sync(
        self,
        client: Any,
        work_id: int,
        old_digest: dict[str, Any] | None,
        *,
        on_ao3_to_read: bool,
        visited_text: str = "",
        prefetched_entries: list[ChapterIndexEntry] | None = None,
    ) -> dict[str, Any] | None:
        """
        When an archived work with >=3 chapters gains 1..12 new tail chapters and existing
        chapter IDs match, download ONLY the new chapter page(s) (~35 KB each) instead of
        re-downloading the entire multi-megabyte ?view_full_work=true HTML.
        Returns summary dict on success, or None to fall back to full fetch_work().
        """
        if not old_digest:
            return None
        old_ch = int(old_digest.get("chapters_count") or 0)
        if old_ch < 3:
            return None
        if not (
            hasattr(client, "fetch_chapter_index_entries")
            and hasattr(client, "fetch_single_chapter")
        ):
            return None

        entries = (
            prefetched_entries
            if prefetched_entries is not None
            else client.fetch_chapter_index_entries(work_id)
        )
        new_total = len(entries)
        delta = new_total - old_ch
        if delta <= 0 or delta > _MAX_DELTA_CHAPTERS:
            return None

        # Verify existing chapter IDs match the prefix of /navigate (detects inserted/deleted chapters)
        db_ch_ids = self.db.get_work_chapter_ids(work_id)
        if len(db_ch_ids) != old_ch:
            return None
        for ch_num, db_cid in db_ch_ids:
            if ch_num < 1 or ch_num > len(entries):
                return None
            nav_cid = entries[ch_num - 1].ao3_chapter_id
            if db_cid is not None and nav_cid is not None and db_cid != nav_cid:
                self._append_log(
                    f"Work #{work_id} had earlier chapters reordered/edited; falling back to full work refresh."
                )
                return None

        tail_entries = entries[old_ch:]
        if any(e.ao3_chapter_id is None for e in tail_entries):
            return None

        self._append_log(
            f"Incremental delta sync for work #{work_id}: fetching only {delta} new chapter(s) "
            f"(#{old_ch + 1}..#{new_total}) instead of all {new_total} chapters..."
        )

        latest_meta: dict[str, Any] | None = None
        new_chapters: list[dict[str, Any]] = []
        for entry in tail_entries:
            assert entry.ao3_chapter_id is not None
            meta, ch_dict = client.fetch_single_chapter(
                work_id,
                entry.ao3_chapter_id,
                entry.chapter_number,
                published_at=entry.published_at,
            )
            if not ch_dict.get("title") and entry.title:
                ch_dict["title"] = entry.title
            latest_meta = meta
            new_chapters.append(ch_dict)

        assert latest_meta is not None
        action = self.db.merge_incremental_work_update(
            work_id,
            latest_meta,
            new_chapters,
            on_ao3_to_read=on_ao3_to_read,
            ao3_last_visited_text=visited_text,
        )
        return {
            "action": action,
            "title": latest_meta.get("title") or old_digest.get("title") or f"Work #{work_id}",
            "chapters_count": max(int(latest_meta.get("chapters_count") or 0), new_total),
            "words": int(latest_meta.get("words") or old_digest.get("words") or 0),
            "delta_chapters": delta,
        }

    # ------------------------------------------------------------------
    # Manual & Background Sync Execution
    # ------------------------------------------------------------------
    def trigger_async_sync(
        self,
        *,
        trigger_source: str = "manual",
        force_refresh_all: bool = False,
        check_wips: bool | None = None,
        max_downloads: int | None = None,
    ) -> bool:
        """Start a sync in a background thread if none is running. Returns True if started."""
        if self._lock.locked():
            return False
        t = threading.Thread(
            target=self.run_sync,
            kwargs={
                "trigger_source": trigger_source,
                "force_refresh_all": force_refresh_all,
                "check_wips": check_wips,
                "max_downloads": max_downloads,
            },
            daemon=True,
            name="ao3-sync-worker",
        )
        t.start()
        return True

    def run_sync(
        self,
        *,
        trigger_source: str = "manual",
        force_refresh_all: bool = False,
        check_wips: bool | None = None,
        max_downloads: int | None = None,
    ) -> dict[str, Any]:
        """Perform a Marked-for-Later sync (or cached catch-up pull) and optional WIP check."""
        if not self._lock.acquire(blocking=False):
            return {"status": "already_running"}

        run_id = self.db.create_sync_run(trigger_source=trigger_source)
        found_count = 0
        downloaded_new = 0
        updated_existing = 0
        wips_checked = 0
        errors_count = 0
        hit_rate_limit = False
        last_words = 0

        with self._state_lock:
            self._state.update(
                {
                    "is_running": True,
                    "phase": "Authenticating with AO3...",
                    "progress_current": 0,
                    "progress_total": 0,
                    "current_item": "",
                    "logs": [],
                }
            )

        try:
            eff = self.get_effective_credentials()
            do_check_wips = (
                eff["check_wips_on_sync"] if check_wips is None else bool(check_wips)
            )
            effective_max_dl = (
                int(eff["max_downloads_per_sync"])
                if max_downloads is None
                else int(max_downloads)
            )
            if force_refresh_all and max_downloads is None:
                effective_max_dl = 0
            wip_cooldown_h = (
                0 if trigger_source == "test" else int(eff["wip_check_cooldown_hours"])
            )
            client = self._client_factory(self.config, self.db)

            self._append_log(
                f"Starting {trigger_source} sync for AO3 user '{eff['username'] or '(unconfigured)'}'..."
            )

            # In Catch-Up Mode, reuse the cached pending queue without re-hitting Marked for Later!
            use_cached_queue = (
                trigger_source == "catchup"
                and not force_refresh_all
                and len(self._cached_pending_queue) > 0
            )

            all_pending: list[PendingWorkItem] = []
            active_ids: set[int] = set()

            if use_cached_queue:
                found_count = self._last_found_on_to_read
                # Drop any item that was manually fetched since the queue was cached
                for item in self._cached_pending_queue:
                    digest = self.db.get_work_sync_digest(item.work_id)
                    if digest is None or (
                        item.stub_chapters > int(digest["chapters_count"])
                    ):
                        all_pending.append(item)
                all_pending = self._order_queue(all_pending)
                self._append_log(
                    f"Catch-up queue active: skipping Marked for Later scan ({len(all_pending)} pending work(s) cached)."
                )
            else:
                self._update_state(phase="Scanning AO3 Marked for Later pages...")
                stubs, deleted_skipped = client.fetch_marked_for_later()
                self._last_list_scan_ts = time.monotonic()
                found_count = len(stubs)
                self._last_found_on_to_read = found_count
                self._append_log(
                    f"Found {found_count} active work(s) on AO3 Marked for Later"
                    + (
                        f" ({deleted_skipped} deleted work(s) skipped)."
                        if deleted_skipped
                        else "."
                    )
                )

                visited_map: dict[int, str] = {}
                for stub in stubs:
                    active_ids.add(stub.work_id)
                    if stub.last_visited_text:
                        visited_map[stub.work_id] = stub.last_visited_text

                    digest = self.db.get_work_sync_digest(stub.work_id)
                    reason = ""
                    if digest is None:
                        reason = "new"
                    elif force_refresh_all:
                        reason = "force_refresh"
                    elif stub.chapters_count > int(digest["chapters_count"]):
                        reason = f"new chapters ({digest['chapters_count']} -> {stub.chapters_count})"
                    elif (
                        stub.updated_date
                        and digest.get("updated_at")
                        and stub.updated_date > digest["updated_at"]
                    ):
                        reason = f"updated on {stub.updated_date}"
                    elif stub.words and abs(stub.words - int(digest["words"])) > 50:
                        reason = "word count changed"

                    if reason:
                        all_pending.append(
                            PendingWorkItem(
                                work_id=stub.work_id,
                                reason=reason,
                                visited_text=stub.last_visited_text,
                                est_words=int(stub.words or 0),
                                stub_chapters=int(stub.chapters_count or 1),
                            )
                        )

                # Update on_ao3_to_read flags without removing previously archived works!
                self.db.update_ao3_to_read_membership(active_ids, visited_map)
                all_pending = self._order_queue(all_pending)

            total_pending_to_read = len(all_pending)
            if effective_max_dl > 0 and len(all_pending) > effective_max_dl:
                to_download = all_pending[:effective_max_dl]
                deferred_items = all_pending[effective_max_dl:]
                self._append_log(
                    f"Paced sync mode: pulling {len(to_download)} of {total_pending_to_read} pending work(s) this cycle "
                    f"({len(deferred_items)} remaining queued for catch-up)."
                )
            else:
                to_download = list(all_pending)
                deferred_items = []

            # Queue archived WIPs (no longer on Marked for Later) only if budget remains & no backlog
            wip_ids: list[int] = []
            remaining_budget = (
                max(0, effective_max_dl - len(to_download))
                if effective_max_dl > 0
                else 30
            )
            if do_check_wips and remaining_budget > 0 and not deferred_items:
                queued_set = {item.work_id for item in all_pending}
                for wid in self.db.get_incomplete_work_ids(
                    limit=30, min_age_hours=wip_cooldown_h
                ):
                    if wid not in queued_set and wid not in active_ids:
                        wip_ids.append(wid)
                        if len(wip_ids) >= remaining_budget:
                            break

            total_tasks = len(to_download) + len(wip_ids)
            self._update_state(
                phase="Downloading works from AO3..." if total_tasks else "Up to date!",
                progress_current=0,
                progress_total=total_tasks,
            )

            if not to_download:
                self._append_log(
                    "All Marked for Later works are already archived and up to date."
                )

            unprocessed_from_batch: list[PendingWorkItem] = []
            step_idx = 0
            for idx, item in enumerate(to_download):
                step_idx += 1
                work_id = item.work_id
                self._update_state(
                    progress_current=step_idx,
                    current_item=f"Work #{work_id} ({item.reason})",
                )
                try:
                    old_digest = self.db.get_work_sync_digest(work_id)
                    delta_res = None
                    if (
                        old_digest is not None
                        and not force_refresh_all
                        and item.reason.startswith("new chapters")
                    ):
                        delta_res = self._try_incremental_delta_sync(
                            client,
                            work_id,
                            old_digest,
                            on_ao3_to_read=True,
                            visited_text=item.visited_text,
                        )

                    if delta_res is not None:
                        updated_existing += 1
                        last_words = int(delta_res["words"])
                        self._recent_failures.pop(work_id, None)
                        self._append_log(
                            f"Delta-updated '{delta_res['title']}' (+{delta_res['delta_chapters']} new ch -> "
                            f"{delta_res['chapters_count']} ch, {delta_res['words']:,} words)."
                        )
                    else:
                        size_hint = (
                            f", ~{item.est_words:,} words" if item.est_words else ""
                        )
                        self._append_log(
                            f"Downloading work #{work_id} ({item.reason}{size_hint})..."
                        )
                        parsed = client.fetch_work(work_id)
                        action = self.db.upsert_work(
                            parsed,
                            on_ao3_to_read=True,
                            ao3_last_visited_text=item.visited_text,
                        )
                        if action == "inserted":
                            downloaded_new += 1
                        else:
                            updated_existing += 1
                        last_words = int(parsed.get("words") or 0)
                        self._recent_failures.pop(work_id, None)
                        self._append_log(
                            f"Saved '{parsed['title']}' ({parsed['chapters_count']} ch, {parsed['words']:,} words)."
                        )
                except AO3RateLimitError as exc:
                    errors_count += 1
                    hit_rate_limit = True
                    self._recent_failures[work_id] = (
                        self._recent_failures.get(work_id, 0) + 1
                    )
                    unprocessed_from_batch.extend(to_download[idx:])
                    remaining = len(unprocessed_from_batch) + len(deferred_items)
                    self._append_log(
                        f"{exc} Entering rate-limit cooldown; {remaining} remaining work(s) preserved in queue."
                    )
                    wip_ids = []
                    break
                except Exception as exc:
                    errors_count += 1
                    self._recent_failures[work_id] = (
                        self._recent_failures.get(work_id, 0) + 1
                    )
                    unprocessed_from_batch.append(item)
                    self._append_log(f"ERROR on work #{work_id}: {exc}")

            # Update cached pending queue with any deferred or failed items (re-ordered so failed items rotate to back)
            self._cached_pending_queue = self._order_queue(
                [*deferred_items, *unprocessed_from_batch]
            )

            # Optional WIP chapter check for older archived WIPs no longer on Marked for Later
            if wip_ids:
                self._update_state(phase="Checking archived WIPs for new chapters...")
                self._append_log(
                    f"Checking {len(wip_ids)} archived WIP(s) for newly posted chapters..."
                )
                for wid in wip_ids:
                    step_idx += 1
                    wips_checked += 1
                    old_digest = self.db.get_work_sync_digest(wid)
                    self._update_state(
                        progress_current=step_idx,
                        current_item=f"WIP #{wid}",
                    )
                    try:
                        old_ch = int(old_digest["chapters_count"]) if old_digest else 0
                        old_updated = (
                            (old_digest.get("updated_at") or "") if old_digest else ""
                        )

                        # Fast lightweight /navigate check first (~20 KB vs multi-MB full work)
                        needs_update = True
                        prefetched_entries: list[ChapterIndexEntry] | None = None
                        if hasattr(client, "fetch_chapter_index_entries") and old_ch >= 1:
                            prefetched_entries = client.fetch_chapter_index_entries(wid)
                            idx_count = len(prefetched_entries)
                            dates = [
                                e.published_at
                                for e in prefetched_entries
                                if e.published_at
                            ]
                            idx_date = max(dates) if dates else ""
                            if (
                                idx_count > 0
                                and idx_count <= old_ch
                                and (
                                    not idx_date
                                    or not old_updated
                                    or idx_date <= old_updated
                                )
                            ):
                                needs_update = False
                                self.db.touch_work_sync_check(wid)
                                self._append_log(
                                    f"WIP #{wid} unchanged ({old_ch} ch confirmed via lightweight index)."
                                )
                        elif hasattr(client, "check_work_chapter_index") and old_ch >= 1:
                            idx_count, idx_date = client.check_work_chapter_index(wid)
                            if (
                                idx_count > 0
                                and idx_count <= old_ch
                                and (
                                    not idx_date
                                    or not old_updated
                                    or idx_date <= old_updated
                                )
                            ):
                                needs_update = False
                                self.db.touch_work_sync_check(wid)
                                self._append_log(
                                    f"WIP #{wid} unchanged ({old_ch} ch confirmed via lightweight index)."
                                )

                        if needs_update:
                            delta_res = self._try_incremental_delta_sync(
                                client,
                                wid,
                                old_digest,
                                on_ao3_to_read=False,
                                prefetched_entries=prefetched_entries,
                            )
                            if delta_res is not None:
                                updated_existing += 1
                                self._append_log(
                                    f"WIP delta-updated! '{delta_res['title']}' now has {delta_res['chapters_count']} chapters "
                                    f"(+{delta_res['delta_chapters']} new ch fetched)."
                                )
                            else:
                                parsed = client.fetch_work(wid)
                                self.db.upsert_work(parsed, on_ao3_to_read=False)
                                if parsed["chapters_count"] > old_ch:
                                    updated_existing += 1
                                    self._append_log(
                                        f"WIP updated! '{parsed['title']}' now has {parsed['chapters_count']} chapters (was {old_ch})."
                                    )
                                else:
                                    self._append_log(
                                        f"Refreshed WIP '{parsed['title']}' ({parsed['chapters_count']} ch)."
                                    )
                    except LookupError:
                        self._append_log(
                            f"WIP #{wid} is no longer on AO3 (404); local backup preserved."
                        )
                    except AO3RateLimitError as exc:
                        errors_count += 1
                        hit_rate_limit = True
                        self._append_log(
                            f"{exc} Stopping WIP checks until after cooldown."
                        )
                        break
                    except Exception as exc:
                        errors_count += 1
                        self._append_log(f"ERROR checking WIP #{wid}: {exc}")

            self._last_rate_limited = hit_rate_limit
            self._last_downloaded_words = last_words
            pending_left = len(self._cached_pending_queue)

            final_status = "completed_with_errors" if errors_count else "completed"
            queue_suffix = (
                f" ({pending_left} queued for catch-up)" if pending_left else ""
            )
            self._append_log(
                f"Sync finished ({final_status}): {downloaded_new} new, {updated_existing} updated, "
                f"{errors_count} error(s){queue_suffix}."
            )
            self.db.finish_sync_run(
                run_id,
                status=final_status,
                found_on_to_read=found_count,
                downloaded_new=downloaded_new,
                updated_existing=updated_existing,
                wips_checked=wips_checked,
                errors_count=errors_count,
                log_text="\n".join(self.get_status()["logs"]),
            )
            self._update_state(
                is_running=False,
                phase="Idle",
                pending_queue_count=pending_left,
                current_item="",
                last_finished_at=utc_now_iso(),
                last_status=final_status,
            )
            return {
                "status": final_status,
                "found_on_to_read": found_count,
                "downloaded_new": downloaded_new,
                "updated_existing": updated_existing,
                "wips_checked": wips_checked,
                "errors_count": errors_count,
                "pending_queue_count": pending_left,
            }

        except AO3RateLimitError as exc:
            errors_count += 1
            self._last_rate_limited = True
            self._append_log(f"Sync rate-limited during list check: {exc}")
            self.db.finish_sync_run(
                run_id,
                status="failed",
                found_on_to_read=found_count,
                downloaded_new=downloaded_new,
                updated_existing=updated_existing,
                wips_checked=wips_checked,
                errors_count=errors_count,
                log_text="\n".join(self.get_status()["logs"]),
            )
            self._update_state(
                is_running=False,
                phase=f"Rate-limited (cooling down): {exc}",
                current_item="",
                last_finished_at=utc_now_iso(),
                last_status="failed",
            )
            return {"status": "failed", "error": str(exc)}
        except Exception as exc:
            errors_count += 1
            self._append_log(f"Sync aborted: {exc}")
            self.db.finish_sync_run(
                run_id,
                status="failed",
                found_on_to_read=found_count,
                downloaded_new=downloaded_new,
                updated_existing=updated_existing,
                wips_checked=wips_checked,
                errors_count=errors_count,
                log_text="\n".join(self.get_status()["logs"]),
            )
            self._update_state(
                is_running=False,
                phase=f"Failed: {exc}",
                current_item="",
                last_finished_at=utc_now_iso(),
                last_status="failed",
            )
            return {"status": "failed", "error": str(exc)}
        finally:
            self._lock.release()

    def fetch_single_work(self, work_id: int) -> dict[str, Any]:
        """Download or refresh an individual AO3 work by ID right now."""
        client = self._client_factory(self.config, self.db)
        parsed = client.fetch_work(work_id)
        existing = self.db.get_work(work_id, include_chapters=False)
        on_to_read = bool(existing["on_ao3_to_read"]) if existing else False
        action = self.db.upsert_work(parsed, on_ao3_to_read=on_to_read)
        self._cached_pending_queue = [
            item for item in self._cached_pending_queue if item.work_id != int(work_id)
        ]
        self._update_state(pending_queue_count=len(self._cached_pending_queue))
        return {"action": action, "work": parsed}

    def queue_series_works(
        self, series_id: int, *, start_sync: bool = True
    ) -> dict[str, Any]:
        """
        Discover all works in an AO3 series (/series/<id>), queue any missing/outdated parts
        into the Catch-Up queue, and kick off a background catch-up pull if idle.
        """
        client = self._client_factory(self.config, self.db)
        stubs = client.fetch_series_stubs(int(series_id))
        existing_queued = {item.work_id for item in self._cached_pending_queue}
        queued_new = 0
        already_archived = 0

        for stub in stubs:
            digest = self.db.get_work_sync_digest(stub.work_id)
            needs_pull = (
                digest is None
                or stub.chapters_count > int(digest["chapters_count"])
            )
            if not needs_pull:
                already_archived += 1
                continue
            if stub.work_id not in existing_queued:
                self._cached_pending_queue.append(
                    PendingWorkItem(
                        work_id=stub.work_id,
                        reason=f"series #{series_id}",
                        est_words=int(stub.words or 0),
                        stub_chapters=int(stub.chapters_count or 1),
                    )
                )
                existing_queued.add(stub.work_id)
                queued_new += 1

        self._cached_pending_queue = self._order_queue(self._cached_pending_queue)
        self._update_state(pending_queue_count=len(self._cached_pending_queue))

        if start_sync and len(self._cached_pending_queue) > 0 and not self._lock.locked():
            self.trigger_async_sync(trigger_source="catchup", max_downloads=1)

        return {
            "total_in_series": len(stubs),
            "queued_count": queued_new,
            "already_archived": already_archived,
        }

    # ------------------------------------------------------------------
    # Adaptive Two-Speed Background Scheduler (Catch-Up / Idle / Cooldown)
    # ------------------------------------------------------------------
    def start_background_scheduler(self) -> None:
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._stop_event.clear()
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name="ao3-sync-scheduler",
        )
        self._scheduler_thread.start()

    def stop_background_scheduler(self) -> None:
        self._stop_event.set()

    def _compute_next_schedule(self, eff: dict[str, Any]) -> tuple[float, str, str]:
        """
        Decide (wait_seconds, scheduler_mode_label, next_trigger_source):
        - Cooldown Mode: 45-60 min after an HTTP 429 rate-limit response.
        - Catch-Up Mode: ~3-3.5 min (or ~5 min after a >300k-word mega-fic) when backlog remains,
          reusing the cached pending queue without re-scanning Marked for Later until 30 min elapses.
        - Idle Mode: normal sync_interval_minutes (~30 min) when all works are caught up.
        """
        interval_min = int(eff["sync_interval_minutes"] or 0)
        catchup_base_s = int(eff["catchup_interval_seconds"] or 180)
        pending_count = len(self._cached_pending_queue)

        if self._last_rate_limited:
            wait_s = max(interval_min * 60, 45 * 60) + random.uniform(15.0, 90.0)
            return wait_s, "Rate-Limit Cooldown", "scheduled"

        if pending_count > 0:
            mega_extra = 110.0 if self._last_downloaded_words > 300_000 else 0.0
            wait_s = catchup_base_s + mega_extra + random.uniform(10.0, 40.0)
            # Re-scan Marked for Later periodically even during long catch-ups
            since_scan = time.monotonic() - self._last_list_scan_ts
            next_trigger = (
                "scheduled" if since_scan >= max(600, interval_min * 60) else "catchup"
            )
            return (
                wait_s,
                f"Catch-Up ({pending_count} queued)",
                next_trigger,
            )

        wait_s = (interval_min * 60) + random.uniform(5.0, 45.0)
        return wait_s, "Idle (Up to date)", "scheduled"

    def _scheduler_loop(self) -> None:
        eff = self.get_effective_credentials()
        if self.config.sync_on_startup and eff["username"] and (
            eff["has_password"] or eff["has_session_cookie"]
        ):
            if not self._stop_event.wait(3.0):
                self.run_sync(trigger_source="startup")

        while not self._stop_event.is_set():
            eff = self.get_effective_credentials()
            interval_min = int(eff["sync_interval_minutes"] or 0)
            if interval_min <= 0:
                self._update_state(
                    scheduler_mode="Disabled", next_scheduled_at="Disabled"
                )
                if self._stop_event.wait(30.0):
                    break
                continue

            wait_s, mode_label, next_trigger = self._compute_next_schedule(eff)
            next_ts = time.time() + wait_s
            next_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_ts))
            self._update_state(
                scheduler_mode=mode_label,
                pending_queue_count=len(self._cached_pending_queue),
                next_scheduled_at=next_iso,
            )

            # Wake every 10s so interval changes or manual sync queue completions take effect quickly
            prev_pending = len(self._cached_pending_queue)
            while time.time() < next_ts:
                if self._stop_event.wait(10.0):
                    return
                new_eff = self.get_effective_credentials()
                if int(new_eff["sync_interval_minutes"] or 0) != interval_min:
                    break
                if len(self._cached_pending_queue) != prev_pending:
                    break
            else:
                curr_eff = self.get_effective_credentials()
                if curr_eff["username"] and (
                    curr_eff["has_password"] or curr_eff["has_session_cookie"]
                ):
                    self.run_sync(trigger_source=next_trigger)
