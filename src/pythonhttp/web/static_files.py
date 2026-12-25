"""Static file serving: MIME types, caching (ETag, Last-Modified, 304), byte ranges (206/416), and path safety."""

from __future__ import annotations

import os
import stat
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from ..core.http_response_writer import HttpDate
from .hosting import HostingEnvironment
from .http_context import HttpContext
from .http_request import HttpRequest
from .http_response import HttpResponse, _is_hidden_or_system

_ONE_YEAR_SECONDS = 365 * 24 * 3600


class MimeTypes:
    """Thread-safe extension-to-MIME-type table matching cshttp."""

    _lock = threading.Lock()
    _map: dict[str, str] = {
        ".html": "text/html", ".htm": "text/html", ".css": "text/css",
        ".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json",
        ".map": "application/json", ".txt": "text/plain", ".md": "text/markdown",
        ".csv": "text/csv", ".xml": "application/xml", ".svg": "image/svg+xml",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
        ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon", ".bmp": "image/bmp",
        ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
        ".eot": "application/vnd.ms-fontobject", ".pdf": "application/pdf", ".zip": "application/zip",
        ".wasm": "application/wasm", ".mp4": "video/mp4", ".webm": "video/webm",
        ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav",
        ".webmanifest": "application/manifest+json",
    }

    @classmethod
    def get(cls, extension_or_filename: str | None) -> str | None:
        if not extension_or_filename:
            return None
        if extension_or_filename.startswith(".") and "/" not in extension_or_filename and "\\" not in extension_or_filename:
            ext = extension_or_filename.lower()
        else:
            _, ext = os.path.splitext(extension_or_filename)
            ext = ext.lower()
        with cls._lock:
            return cls._map.get(ext)

    @classmethod
    def set(cls, extension: str, content_type: str) -> None:
        if not extension or not extension.startswith("."):
            raise ValueError("Extension must start with '.'.")
        with cls._lock:
            cls._map[extension.lower()] = content_type


class StaticFileOptions:
    """Policy options for StaticFiles.try_serve."""

    def __init__(
        self,
        request_prefix: str,
        physical_path: str,
        *,
        max_age: timedelta | float = timedelta(hours=1),
        immutable_when_versioned: bool = True,
        version_query_key: str = "v",
        max_age_override: Callable[[str], timedelta | None] | None = None,
        use_validators: bool = True,
        serve_unknown_file_types: bool = False,
        default_content_type: str = "application/octet-stream",
        pass_through_when_missing: bool = False,
    ) -> None:
        self.request_prefix = request_prefix
        self.physical_path = physical_path
        self.max_age = max_age if isinstance(max_age, timedelta) else timedelta(seconds=max_age)
        self.immutable_when_versioned = immutable_when_versioned
        self.version_query_key = version_query_key
        self.max_age_override = max_age_override
        self.use_validators = use_validators
        self.serve_unknown_file_types = serve_unknown_file_types
        self.default_content_type = default_content_type
        self.pass_through_when_missing = pass_through_when_missing


class StaticFiles:
    """
    Serves files from a folder: MIME types, caching (Cache-Control, ETag, Last-Modified, 304),
    single byte ranges (206/416), HEAD, and path-traversal protection.
    """

    @staticmethod
    def try_serve(
        first: HttpContext | StaticFileOptions | str,
        second: StaticFileOptions | str | None = None,
        third: str | None = None,
    ) -> bool:
        """
        Overloads matching cshttp:
        - try_serve("/static/", "public/static")
        - try_serve(options)
        - try_serve(ctx, "/static/", "public/static")
        - try_serve(ctx, options)
        """
        if isinstance(first, HttpContext):
            ctx = first
            if isinstance(second, StaticFileOptions):
                options = second
            elif isinstance(second, str) and isinstance(third, str):
                options = StaticFileOptions(second, third)
            else:
                raise TypeError("Invalid arguments to StaticFiles.try_serve")
        elif isinstance(first, StaticFileOptions):
            ctx = HttpContext.current
            if ctx is None:
                raise RuntimeError("StaticFiles.try_serve requires an active HttpContext.")
            options = first
        elif isinstance(first, str) and isinstance(second, str):
            ctx = HttpContext.current
            if ctx is None:
                raise RuntimeError("StaticFiles.try_serve requires an active HttpContext.")
            options = StaticFileOptions(first, second)
        else:
            raise TypeError("Invalid arguments to StaticFiles.try_serve")

        req = ctx.request
        res = ctx.response

        prefix = options.request_prefix or "/"
        if not prefix.endswith("/"):
            prefix += "/"
        path = req.path
        if not path.lower().startswith(prefix.lower()):
            return False
        rel = path[len(prefix) :]

        root = _resolve_root(options.physical_path)
        full = StaticFiles.safe_combine(root, rel)
        if full is None or _has_dot_name(rel):
            return _not_found(res, options)

        try:
            st = os.stat(full)
        except OSError:
            return _not_found(res, options)

        if not stat.S_ISREG(st.st_mode) or _is_hidden_or_system(st):
            return _not_found(res, options)

        content_type = MimeTypes.get(full)
        if content_type is None:
            if not options.serve_unknown_file_types:
                return _not_found(res, options)
            content_type = options.default_content_type

        method = req.http_method
        if method not in ("GET", "HEAD"):
            res.status_code = 405
            res.append_header("Allow", "GET, HEAD")
            res.content_type = "text/plain"
            res.write("Method Not Allowed")
            return True

        length = st.st_size
        last_modified = datetime.fromtimestamp(int(st.st_mtime), tz=timezone.utc)
        etag = f'"{st.st_mtime_ns:x}-{length:x}"'

        res.content_type = content_type
        res.cache_control = _cache_control_for(req, rel, options)
        res.append_header("Accept-Ranges", "bytes")
        if options.use_validators:
            res.append_header("ETag", etag)
            res.append_header("Last-Modified", HttpDate.format(last_modified))

            if StaticFiles.is_not_modified(req, etag, last_modified):
                res.status_code = 304
                return True

        range_hdr = req.head.headers.get("Range")
        if range_hdr is not None and method == "GET" and StaticFiles.if_range_matches(req, etag, last_modified):
            r_status, start, end = StaticFiles.parse_range(range_hdr, length)
            if r_status == 416:
                res.status_code = 416
                res.append_header("Content-Range", f"bytes */{length}")
                return True
            if r_status == 206:
                res.status_code = 206
                res.append_header("Content-Range", f"bytes {start}-{end}/{length}")
                res.transmit_file(full, start, end - start + 1)
                return True

        res.transmit_file(full, 0, length)
        return True

    @staticmethod
    def safe_combine(root: str | None, rel: str | None) -> str | None:
        """Maps a decoded relative URL path into root, or None if it is unsafe or escapes root."""
        if not root or not rel:
            return None
        root_full = os.path.abspath(root)
        if not root_full.endswith(os.sep):
            root_full += os.sep
        if rel.startswith("~/"):
            rel = rel[2:]
        elif rel.startswith("/"):
            rel = rel[1:]
        if not rel:
            return None
        if "\x00" in rel or "\\" in rel or ":" in rel:
            return None
        for seg in rel.split("/"):
            if not seg or seg in (".", ".."):
                return None
            if seg[-1] in (".", " "):
                return None  # Windows silently strips trailing dots/spaces
            for ch in seg:
                if ord(ch) < 0x20:
                    return None
        try:
            full = os.path.abspath(os.path.join(root_full, rel.replace("/", os.sep)))
        except Exception:
            return None
        if os.name == "nt":
            return full if full.lower().startswith(root_full.lower()) else None
        return full if full.startswith(root_full) else None

    @staticmethod
    def is_not_modified(req: HttpRequest, etag: str, last_modified: datetime) -> bool:
        inm = req.head.headers.get_combined("If-None-Match")
        if inm is not None:
            for part in inm.split(","):
                t = part.strip()
                if t == "*":
                    return True
                if t.startswith("W/"):
                    t = t[2:]
                if t == etag:
                    return True
            return False  # If-None-Match takes precedence over If-Modified-Since
        ims = HttpDate.try_parse(req.head.headers.get("If-Modified-Since"))
        if ims is not None:
            return last_modified <= ims
        return False

    @staticmethod
    def if_range_matches(req: HttpRequest, etag: str, last_modified: datetime) -> bool:
        if_range = req.head.headers.get("If-Range")
        if if_range is None:
            return True
        if_range = if_range.strip()
        if if_range.startswith('"'):
            return if_range == etag
        dt = HttpDate.try_parse(if_range)
        return dt is not None and dt == last_modified

    @staticmethod
    def parse_range(header: str, length: int) -> tuple[int, int, int]:
        """Returns (status, start, end): 200 = ignore header, 206 = satisfiable single range, 416 = unsatisfiable."""
        h = header.strip()
        if not h.lower().startswith("bytes="):
            return 200, 0, 0
        spec = h[6:].strip()
        if "," in spec:
            return 200, 0, 0  # multiple ranges: send the whole file
        dash = spec.find("-")
        if dash < 0:
            return 200, 0, 0
        a = spec[:dash].strip()
        b = spec[dash + 1 :].strip()
        if not a:
            y = _try_digits(b)
            if y is None:
                return 200, 0, 0
            if y == 0 or length == 0:
                return 416, 0, 0
            return 206, max(0, length - y), length - 1
        x = _try_digits(a)
        if x is None:
            return 200, 0, 0
        if not b:
            y = length - 1
        else:
            y = _try_digits(b)
            if y is None or y < x:
                return 200, 0, 0
            if y > length - 1:
                y = length - 1
        if x >= length:
            return 416, 0, 0
        return 206, x, y


def _has_dot_name(rel: str) -> bool:
    """Dot files and folders ('.git', '.env.json') are private; '.well-known' is public (RFC 8615)."""
    for seg in rel.split("/"):
        if seg.startswith(".") and seg != ".well-known":
            return True
    return False


def _not_found(res: HttpResponse, opts: StaticFileOptions) -> bool:
    if opts.pass_through_when_missing:
        return False
    res.status_code = 404
    res.content_type = "text/plain"
    res.write("Not Found")
    return True


def _resolve_root(physical: str) -> str:
    if not physical:
        raise ValueError("StaticFileOptions.physical_path is required.")
    root = physical if os.path.isabs(physical) else os.path.join(HostingEnvironment.get_application_physical_path(), physical)
    root = os.path.abspath(root)
    if not root.endswith(os.sep):
        root += os.sep
    return root


def _cache_control_for(req: HttpRequest, rel: str, opts: StaticFileOptions) -> str:
    if opts.immutable_when_versioned and opts.version_query_key and req.query_string[opts.version_query_key] is not None:
        return f"public, max-age={_ONE_YEAR_SECONDS}, immutable"
    max_age = opts.max_age
    if opts.max_age_override is not None:
        over = opts.max_age_override(rel)
        if over is not None:
            max_age = over
    if max_age <= timedelta(0):
        return "no-cache"
    return f"public, max-age={int(max_age.total_seconds())}"


def _try_digits(s: str) -> int | None:
    if not s or len(s) > 18 or not s.isascii() or not s.isdigit():
        return None
    return int(s)
