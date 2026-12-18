"""Lightweight PEP-3333 WSGI micro-framework (routing, MultiDict query/form, cookies, static files)."""

from __future__ import annotations

import json
import mimetypes
import re
import traceback
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP as EMAIL_HTTP_POLICY
from http import HTTPStatus
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlencode

MAX_UPLOAD_BYTES = 128 * 1024 * 1024  # 128 MB max upload payload


@dataclass
class UploadedFile:
    filename: str
    content_type: str
    data: bytes


mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/epub+zip", ".epub")


class MultiDict:
    """Read-only dictionary supporting both single-value get() and multi-value getlist()."""

    def __init__(self, raw: dict[str, list[str]] | None = None):
        self._data: dict[str, list[str]] = raw or {}

    def get(self, key: str, default: str = "") -> str:
        vals = self._data.get(key)
        return vals[-1] if vals else default

    def getlist(self, key: str) -> list[str]:
        return list(self._data.get(key, []))

    def keys(self):
        return self._data.keys()

    def items_multi(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for k, vals in self._data.items():
            for v in vals:
                out.append((k, v))
        return out

    def to_query_without(self, *drop_keys: str) -> str:
        pairs = [(k, v) for k, v in self.items_multi() if k not in drop_keys and v != ""]
        return urlencode(pairs)


class Request:
    """Encapsulates an incoming WSGI HTTP request."""

    def __init__(self, environ: dict[str, Any]):
        self.environ = environ
        self.method: str = (environ.get("REQUEST_METHOD") or "GET").upper()
        # Decode PATH_INFO properly (WSGI passes ISO-8859-1 decoded UTF-8 bytes)
        raw_path = environ.get("PATH_INFO") or "/"
        try:
            self.path = raw_path.encode("latin-1").decode("utf-8")
        except UnicodeError:
            self.path = raw_path
        self.query_string: str = environ.get("QUERY_STRING") or ""
        self.args = MultiDict(
            parse_qs(self.query_string, keep_blank_values=False, encoding="utf-8")
        )

        self.cookies: dict[str, str] = {}
        raw_cookie = environ.get("HTTP_COOKIE") or ""
        if raw_cookie:
            sc = SimpleCookie()
            try:
                sc.load(raw_cookie)
                for k, morsel in sc.items():
                    self.cookies[k] = unquote(morsel.value)
            except Exception:
                pass

        self._form: MultiDict | None = None
        self._files: dict[str, list[UploadedFile]] | None = None
        self._body: bytes | None = None

    @property
    def headers(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for k, v in self.environ.items():
            if k.startswith("HTTP_"):
                header_name = k[5:].replace("_", "-").title()
                result[header_name] = str(v)
        return result

    @property
    def body(self) -> bytes:
        if self._body is None:
            try:
                length = int(self.environ.get("CONTENT_LENGTH") or "0")
            except ValueError:
                length = 0
            if length > MAX_UPLOAD_BYTES:
                raise ValueError(
                    f"Upload size ({length // (1024 * 1024)} MB) exceeds 128 MB limit."
                )
            stream = self.environ.get("wsgi.input")
            self._body = stream.read(length) if (stream and length > 0) else b""
        return self._body

    def _parse_body_fields(self) -> None:
        if self._form is not None and self._files is not None:
            return
        raw_ctype = self.environ.get("CONTENT_TYPE") or ""
        ctype_lower = raw_ctype.lower()
        form_dict: dict[str, list[str]] = {}
        files_dict: dict[str, list[UploadedFile]] = {}

        if "application/x-www-form-urlencoded" in ctype_lower:
            text = self.body.decode("utf-8", errors="replace")
            form_dict = parse_qs(text, keep_blank_values=True, encoding="utf-8")
        elif "multipart/form-data" in ctype_lower and self.body:
            pseudo_msg = (
                f"Content-Type: {raw_ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode(
                    "latin-1", errors="ignore"
                )
                + self.body
            )
            msg = BytesParser(policy=EMAIL_HTTP_POLICY).parsebytes(pseudo_msg)
            if msg.is_multipart():
                for part in msg.iter_parts():
                    if part.get_content_disposition() != "form-data":
                        continue
                    field_name = part.get_param("name", header="content-disposition")
                    if not field_name:
                        continue
                    filename = part.get_filename()
                    payload = part.get_payload(decode=True) or b""
                    if filename is not None:
                        if filename.strip() or payload:
                            files_dict.setdefault(str(field_name), []).append(
                                UploadedFile(
                                    filename=Path(str(filename)).name,
                                    content_type=part.get_content_type()
                                    or "application/octet-stream",
                                    data=payload,
                                )
                            )
                    else:
                        charset = part.get_content_charset() or "utf-8"
                        val = payload.decode(charset, errors="replace")
                        form_dict.setdefault(str(field_name), []).append(val)

        self._form = MultiDict(form_dict)
        self._files = files_dict

    @property
    def form(self) -> MultiDict:
        self._parse_body_fields()
        assert self._form is not None
        return self._form

    @property
    def files(self) -> dict[str, list[UploadedFile]]:
        self._parse_body_fields()
        assert self._files is not None
        return self._files


class Response:
    """Encapsulates an outgoing WSGI HTTP response."""

    def __init__(
        self,
        body: bytes | str = b"",
        status: int = 200,
        content_type: str = "text/html; charset=utf-8",
        headers: dict[str, str] | None = None,
    ):
        self.body: bytes = body.encode("utf-8") if isinstance(body, str) else body
        self.status = int(status)
        self.headers: list[tuple[str, str]] = [("Content-Type", content_type)]
        if headers:
            for k, v in headers.items():
                self.headers.append((k, v))

    def set_cookie(
        self,
        key: str,
        value: str,
        *,
        max_age: int = 86400 * 365,
        path: str = "/",
        http_only: bool = True,
    ) -> None:
        sc = SimpleCookie()
        sc[key] = value
        sc[key]["path"] = path
        sc[key]["max-age"] = max_age
        sc[key]["samesite"] = "Lax"
        if http_only:
            sc[key]["httponly"] = True
        header_val = sc.output(header="").strip()
        self.headers.append(("Set-Cookie", header_val))


def redirect(location: str, status: int = 303) -> Response:
    return Response(
        body=b"",
        status=status,
        content_type="text/plain; charset=utf-8",
        headers={"Location": location},
    )


def json_response(payload: Any, status: int = 200) -> Response:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return Response(
        body=raw,
        status=status,
        content_type="application/json; charset=utf-8",
    )


_PARAM_RE = re.compile(r"<(?:(int|path):)?([a-zA-Z_][a-zA-Z0-9_]*)>")


def _compile_route(pattern: str) -> re.Pattern[str]:
    if pattern == "/":
        return re.compile(r"^/$")
    pos = 0
    parts = ["^"]
    for m in _PARAM_RE.finditer(pattern):
        parts.append(re.escape(pattern[pos : m.start()]))
        kind, name = m.group(1), m.group(2)
        if kind == "int":
            parts.append(f"(?P<{name}>\\d+)")
        elif kind == "path":
            parts.append(f"(?P<{name}>.+)")
        else:
            parts.append(f"(?P<{name}>[^/]+)")
        pos = m.end()
    parts.append(re.escape(pattern[pos:]))
    parts.append("/?$")
    return re.compile("".join(parts))


class WebApp:
    """Minimal, zero-dependency WSGI router with static file support."""

    def __init__(self, static_dir: Path):
        self.static_dir = Path(static_dir).resolve()
        self._routes: list[tuple[re.Pattern[str], set[str], Callable[..., Response]]] = []
        self.error_handler: Callable[[Request, int, str], Response] | None = None

    def route(self, pattern: str, methods: tuple[str, ...] = ("GET",)):
        regex = _compile_route(pattern)
        allowed = {m.upper() for m in methods}

        def decorator(fn: Callable[..., Response]):
            self._routes.append((regex, allowed, fn))
            return fn

        return decorator

    def _serve_static(self, rel_path: str, has_version_query: bool = False) -> Response | None:
        candidate = (self.static_dir / rel_path).resolve()
        if not str(candidate).startswith(str(self.static_dir)) or not candidate.is_file():
            return None
        mime, _ = mimetypes.guess_type(str(candidate))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type += "; charset=utf-8"
        cache_hdr = (
            "public, max-age=604800, immutable"
            if has_version_query
            else "public, max-age=60, must-revalidate"
        )
        return Response(
            body=candidate.read_bytes(),
            status=200,
            content_type=content_type,
            headers={"Cache-Control": cache_hdr},
        )

    def dispatch(self, request: Request) -> Response:
        if request.path.startswith("/static/"):
            rel = request.path[len("/static/") :]
            has_v = bool(request.args.get("v", ""))
            resp = self._serve_static(rel, has_version_query=has_v)
            if resp is not None:
                return resp
            return self._handle_error(request, 404, "Static file not found.")

        method_mismatch = False
        for regex, methods, handler in self._routes:
            m = regex.match(request.path)
            if not m:
                continue
            if request.method not in methods:
                method_mismatch = True
                continue
            kwargs: dict[str, Any] = {}
            for k, v in m.groupdict().items():
                kwargs[k] = unquote(v)
            return handler(request, **kwargs)

        if method_mismatch:
            return self._handle_error(request, 405, "Method Not Allowed")
        return self._handle_error(
            request,
            404,
            "The page you were looking for doesn't exist in your local archive.",
        )

    def _handle_error(self, request: Request, status: int, message: str) -> Response:
        if self.error_handler:
            return self.error_handler(request, status, message)
        return Response(
            body=f"<h1>{status}</h1><p>{message}</p>",
            status=status,
        )

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]):
        req = Request(environ)
        try:
            resp = self.dispatch(req)
        except Exception as exc:
            traceback.print_exc()
            resp = self._handle_error(req, 500, f"Internal error: {exc}")

        try:
            phrase = HTTPStatus(resp.status).phrase
        except ValueError:
            phrase = "OK"
        status_line = f"{resp.status} {phrase}"
        headers = list(resp.headers) + [("Content-Length", str(len(resp.body)))]
        start_response(status_line, headers)
        return [resp.body]
