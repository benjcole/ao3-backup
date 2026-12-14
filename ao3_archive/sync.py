"""Sync manager and background daemon scheduler for AO3 Marked for Later & WIP updates."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable

from ao3_archive.ao3_client import AO3Client, AO3RateLimitError
from ao3_archive.db import ArchiveDB, utc_now_iso
from config import Config

logger = logging.getLogger(__name__)

_WORK_URL_ID_RE = re.compile(r"(?:works/|^\s*)(\d+)\b")


def extract_work_id(raw_input: str) -> int | None:
    m = _WORK_URL_ID_RE.search(raw_input.strip())
    return int(m.group(1)) if m else None


class SyncManager:
    """Coordinates manual and scheduled background syncs without overlapping runs."""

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

        self._state_lock = threading.Lock()
        self._state: dict[str, Any] = {
            "is_running": False,
            "phase": "idle",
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
        """Perform a full Marked-for-Later sync (and optional WIP update pass) synchronously."""
        if not self._lock.acquire(blocking=False):
            return {"status": "already_running"}

        run_id = self.db.create_sync_run(trigger_source=trigger_source)
        found_count = 0
        downloaded_new = 0
        updated_existing = 0
        wips_checked = 0
        errors_count = 0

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
            self._update_state(phase="Scanning AO3 Marked for Later pages...")
            stubs, deleted_skipped = client.fetch_marked_for_later()
            found_count = len(stubs)
            self._append_log(
                f"Found {found_count} active work(s) on AO3 Marked for Later"
                + (f" ({deleted_skipped} deleted work(s) skipped)." if deleted_skipped else ".")
            )

            # Decide which Marked for Later works need downloading or chapter updates
            to_download: list[tuple[int, str, str]] = []  # (work_id, reason, visited_text)
            active_ids: set[int] = set()
            visited_map: dict[int, str] = {}

            for stub in stubs:
                active_ids.add(stub.work_id)
                if stub.last_visited_text:
                    visited_map[stub.work_id] = stub.last_visited_text

                digest = self.db.get_work_sync_digest(stub.work_id)
                if digest is None:
                    to_download.append((stub.work_id, "new", stub.last_visited_text))
                elif force_refresh_all:
                    to_download.append((stub.work_id, "force_refresh", stub.last_visited_text))
                elif stub.chapters_count > int(digest["chapters_count"]):
                    to_download.append(
                        (
                            stub.work_id,
                            f"new chapters ({digest['chapters_count']} -> {stub.chapters_count})",
                            stub.last_visited_text,
                        )
                    )
                elif (
                    stub.updated_date
                    and digest.get("updated_at")
                    and stub.updated_date > digest["updated_at"]
                ):
                    to_download.append(
                        (
                            stub.work_id,
                            f"updated on {stub.updated_date}",
                            stub.last_visited_text,
                        )
                    )
                elif stub.words and abs(stub.words - int(digest["words"])) > 50:
                    to_download.append(
                        (stub.work_id, "word count changed", stub.last_visited_text)
                    )

            # Update on_ao3_to_read flags without removing previously archived works!
            self.db.update_ao3_to_read_membership(active_ids, visited_map)

            # Deprioritize works that recently errored so they never head-of-line block newer works
            if len(to_download) > 1 and self._recent_failures:
                to_download = [
                    item
                    for _, item in sorted(
                        enumerate(to_download),
                        key=lambda pair: (self._recent_failures.get(pair[1][0], 0), pair[0]),
                    )
                ]

            total_pending_to_read = len(to_download)
            deferred_to_read = 0
            if effective_max_dl > 0 and len(to_download) > effective_max_dl:
                deferred_to_read = len(to_download) - effective_max_dl
                to_download = to_download[:effective_max_dl]
                self._append_log(
                    f"Paced sync mode: pulling {len(to_download)} of {total_pending_to_read} pending work(s) this cycle "
                    f"({deferred_to_read} remaining queued for upcoming syncs)."
                )

            # Queue archived WIPs (no longer on Marked for Later) if budget remains
            wip_ids: list[int] = []
            remaining_budget = (
                max(0, effective_max_dl - len(to_download))
                if effective_max_dl > 0
                else 30
            )
            if do_check_wips and remaining_budget > 0:
                queued_set = {wid for wid, _, _ in to_download}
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
                self._append_log("All Marked for Later works are already archived and up to date.")

            step_idx = 0
            for work_id, reason, visited_text in to_download:
                step_idx += 1
                self._update_state(
                    progress_current=step_idx,
                    current_item=f"Work #{work_id} ({reason})",
                )
                try:
                    self._append_log(f"Downloading work #{work_id} ({reason})...")
                    parsed = client.fetch_work(work_id)
                    action = self.db.upsert_work(
                        parsed,
                        on_ao3_to_read=True,
                        ao3_last_visited_text=visited_text,
                    )
                    if action == "inserted":
                        downloaded_new += 1
                    else:
                        updated_existing += 1
                    self._recent_failures.pop(work_id, None)
                    self._append_log(
                        f"Saved '{parsed['title']}' ({parsed['chapters_count']} ch, {parsed['words']:,} words)."
                    )
                except AO3RateLimitError as exc:
                    errors_count += 1
                    self._recent_failures[work_id] = self._recent_failures.get(work_id, 0) + 1
                    remaining = (len(to_download) - step_idx + 1) + deferred_to_read
                    self._append_log(
                        f"{exc} Stopping this run; the {remaining} remaining work(s) will be fetched on the next sync."
                    )
                    wip_ids = []
                    break
                except Exception as exc:
                    errors_count += 1
                    self._recent_failures[work_id] = self._recent_failures.get(work_id, 0) + 1
                    self._append_log(f"ERROR on work #{work_id}: {exc}")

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
                        old_updated = (old_digest.get("updated_at") or "") if old_digest else ""

                        # Fast lightweight /navigate check first (~20 KB vs multi-MB full work)
                        needs_full_fetch = True
                        if hasattr(client, "check_work_chapter_index") and old_ch >= 1:
                            idx_count, idx_date = client.check_work_chapter_index(wid)
                            if (
                                idx_count > 0
                                and idx_count <= old_ch
                                and (not idx_date or not old_updated or idx_date <= old_updated)
                            ):
                                needs_full_fetch = False
                                self.db.touch_work_sync_check(wid)
                                self._append_log(
                                    f"WIP #{wid} unchanged ({old_ch} ch confirmed via lightweight index)."
                                )

                        if needs_full_fetch:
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
                        self._append_log(f"{exc} Stopping WIP checks until the next sync.")
                        break
                    except Exception as exc:
                        errors_count += 1
                        self._append_log(f"ERROR checking WIP #{wid}: {exc}")

            final_status = "completed_with_errors" if errors_count else "completed"
            self._append_log(
                f"Sync finished ({final_status}): {downloaded_new} new, {updated_existing} updated, {errors_count} error(s)."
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
            }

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
        return {"action": action, "work": parsed}

    # ------------------------------------------------------------------
    # Background Scheduler Thread (for full-time Alpine LXC operation)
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

    def _scheduler_loop(self) -> None:
        eff = self.get_effective_credentials()
        if self.config.sync_on_startup and eff["username"] and (
            eff["has_password"] or eff["has_session_cookie"]
        ):
            # Give the HTTP server 3 seconds to bind first, then run initial startup sync
            if not self._stop_event.wait(3.0):
                self.run_sync(trigger_source="startup")

        while not self._stop_event.is_set():
            eff = self.get_effective_credentials()
            interval_min = int(eff["sync_interval_minutes"] or 0)
            if interval_min <= 0:
                self._update_state(next_scheduled_at="Disabled")
                if self._stop_event.wait(30.0):
                    break
                continue

            next_ts = time.time() + interval_min * 60
            next_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_ts))
            self._update_state(next_scheduled_at=next_iso)

            # Wake every 15s so interval changes in Web Settings take effect immediately
            while time.time() < next_ts:
                if self._stop_event.wait(15.0):
                    return
                new_interval = int(
                    self.get_effective_credentials()["sync_interval_minutes"] or 0
                )
                if new_interval != interval_min:
                    break
            else:
                curr_eff = self.get_effective_credentials()
                if curr_eff["username"] and (
                    curr_eff["has_password"] or curr_eff["has_session_cookie"]
                ):
                    self.run_sync(trigger_source="scheduled")
