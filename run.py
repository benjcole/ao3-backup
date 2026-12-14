#!/usr/bin/env python3
"""Entrypoint for running the Local AO3 Archive web server and background sync daemon."""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

from ao3_archive.app import create_app
from config import Config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ao3_archive")


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class QuietWSGIRequestHandler(WSGIRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        # Suppress noisy status/healthcheck polling logs while logging page views
        if args and isinstance(args[0], str) and (
            "/api/sync/status" in args[0]
            or "/healthz" in args[0]
            or "/api/works/" in args[0]
        ):
            return
        logger.info("%s - %s", self.address_string(), fmt % args)


def get_wsgi_application():
    """Factory for external WSGI servers such as `gunicorn 'run:get_wsgi_application()'`."""
    cfg = Config.from_env()
    app = create_app(cfg)
    app.sync_manager.start_background_scheduler()  # type: ignore[attr-defined]
    return app


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Local AO3 Archive & Marked-for-Later Sync Server"
    )
    parser.add_argument(
        "--host", default=None, help="Bind host (default: AO3_HOST or 0.0.0.0)"
    )
    parser.add_argument(
        "--port", type=int, default=None, help="Bind port (default: AO3_PORT or 8000)"
    )
    parser.add_argument(
        "--sync-now",
        action="store_true",
        help="Run a one-shot Marked-for-Later sync in the foreground and exit",
    )
    parser.add_argument(
        "--sync-all",
        action="store_true",
        help="With --sync-now, download all pending works instead of 1",
    )
    parser.add_argument(
        "--no-scheduler",
        action="store_true",
        help="Disable background scheduled sync thread",
    )
    args = parser.parse_args()

    cfg = Config.from_env()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port

    app = create_app(cfg)

    if args.sync_now:
        max_dl = 0 if args.sync_all else None
        res = app.sync_manager.run_sync(trigger_source="cli", max_downloads=max_dl)  # type: ignore[attr-defined]
        logger.info("CLI sync result: %s", res)
        return

    if not args.no_scheduler:
        app.sync_manager.start_background_scheduler()  # type: ignore[attr-defined]

    server = ThreadingWSGIServer((cfg.host, cfg.port), QuietWSGIRequestHandler)
    server.set_app(app)

    def _graceful_shutdown(signum: int, _frame) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s — shutting down AO3 Local Archive cleanly...", sig_name)
        app.sync_manager.stop_background_scheduler()  # type: ignore[attr-defined]
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _graceful_shutdown)
    signal.signal(signal.SIGINT, _graceful_shutdown)

    logger.info(
        "AO3 Local Archive running on http://%s:%d (data dir: %s)",
        cfg.host,
        cfg.port,
        cfg.data_dir,
    )
    try:
        server.serve_forever()
    finally:
        app.sync_manager.stop_background_scheduler()  # type: ignore[attr-defined]
        server.server_close()
        logger.info("AO3 Local Archive stopped.")


if __name__ == "__main__":
    main()
