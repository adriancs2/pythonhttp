"""Application-facing HttpResponse: buffered Content-Length, chunked streaming, and TransmitFile."""

from __future__ import annotations

import codecs
import os
import stat
from datetime import datetime, timezone
from typing import Protocol

from ..core.http_chars import HttpChars
from ..core.http_headers import HttpHeaders
from ..core.http_request_head import HttpRequestHead
from ..core.http_response_writer import HttpDate, HttpResponseWriter, HttpStatus
from .common import HttpException, HttpResponseEndException
from .cookies_and_files import HttpCookie, HttpCookieCollection
from .http_cache_policy import HttpCachePolicy
from .http_context import HttpContext
from . import http_utility

_FILE_CHUNK_SIZE = 64 * 1024
_FRAMING_HEADERS = frozenset(("content-length", "transfer-encoding", "connection", "keep-alive"))


class IHttpResponseSink(Protocol):
    """Where response bytes go. Supplied by the server (or by a test)."""

    def write(self, data: bytes | bytearray | memoryview) -> None: ...
    def flush(self) -> None: ...

    @property
    def is_connected(self) -> bool: ...


class _Segment:
    __slots__ = ("data", "file_path", "file_offset", "file_length")

    def __init__(
        self,
        data: bytes | bytearray | None = None,
        file_path: str | None = None,
        file_offset: int = 0,
        file_length: int = 0,
    ) -> None:
        self.data = data
        self.file_path = file_path
        self.file_offset = file_offset
        self.file_length = file_length

    @property
    def size(self) -> int:
        return len(self.data) if self.data is not None else self.file_length


class HttpResponse:
    """
    The response as an application sees it, with cshttp / System.Web semantics.

    Buffered by default: when the handler finishes, everything is sent with a Content-Length.
    flush() (or buffer_output = False) sends headers early and switches to chunked encoding.
    transmit_file() queues the file and streams it in 64 KB chunks at send time.
    """

    def __init__(self, sink: IHttpResponseSink, request: HttpRequestHead | None = None) -> None:
        if sink is None:
            raise ValueError("sink is required")
        self._sink = sink
        self._is_head = request is not None and request.is_head
        self._http11 = request is None or request.version_minor >= 1
        self._request_keep_alive = request is None or request.keep_alive
        self._keep_alive = self._request_keep_alive

        self._status_code = 200
        self._status_description: str | None = None
        self._content_type = "text/html"
        self._content_type_explicit = False
        self._charset = "utf-8"
        self._content_encoding = "utf-8"
        self._cache_control: str | None = "private"
        self._redirect_location: str | None = None
        self._headers = HttpHeaders()
        self._cookies = HttpCookieCollection()
        self._segments: list[_Segment] = []

        self._headers_sent = False
        self._ended = False
        self._completed = False
        self._chunked = False
        self._no_body_framing = False
        self._fixed_length = -1
        self._body_sent = 0
        self._cache: HttpCachePolicy | None = None

        self.buffer_output = True
        self.suppress_content = False
        self.is_request_being_redirected = False
        self.server_header: str | None = None

    # ---------------- status and headers ----------------

    @property
    def status_code(self) -> int:
        return self._status_code

    @status_code.setter
    def status_code(self, value: int) -> None:
        self._ensure_headers_not_sent("Server cannot set status after HTTP headers have been sent.")
        if value < 100 or value > 999:
            raise ValueError("status_code must be between 100 and 999")
        self._status_code = value
        self._status_description = None

    @property
    def status_description(self) -> str:
        return self._status_description if self._status_description is not None else HttpStatus.get_reason_phrase(self._status_code)

    @status_description.setter
    def status_description(self, value: str | None) -> None:
        self._ensure_headers_not_sent("Server cannot set status after HTTP headers have been sent.")
        if not HttpChars.is_safe_field_value(value):
            raise ValueError("Invalid status description.")
        self._status_description = value

    @property
    def status(self) -> str:
        return f"{self._status_code} {self.status_description}"

    @property
    def content_type(self) -> str:
        return self._content_type

    @content_type.setter
    def content_type(self, value: str) -> None:
        self._ensure_headers_not_sent("Server cannot set content type after HTTP headers have been sent.")
        self._content_type = value
        self._content_type_explicit = True

    @property
    def charset(self) -> str:
        return self._charset

    @charset.setter
    def charset(self, value: str) -> None:
        self._ensure_headers_not_sent("Server cannot set charset after HTTP headers have been sent.")
        self._charset = value
        if value:
            try:
                codecs.lookup(value)
                self._content_encoding = value
            except LookupError:
                pass

    @property
    def content_encoding(self) -> str:
        return self._content_encoding

    @content_encoding.setter
    def content_encoding(self, value: str) -> None:
        if not value:
            raise ValueError("content_encoding is required")
        self._ensure_headers_not_sent("Server cannot set content encoding after HTTP headers have been sent.")
        codecs.lookup(value)
        self._content_encoding = value
        self._charset = value

    @property
    def cache_control(self) -> str | None:
        return self._cache_control

    @cache_control.setter
    def cache_control(self, value: str | None) -> None:
        self._ensure_headers_not_sent("Server cannot set cache control after HTTP headers have been sent.")
        self._cache_control = value

    @property
    def redirect_location(self) -> str | None:
        return self._redirect_location

    @redirect_location.setter
    def redirect_location(self, value: str | None) -> None:
        self._ensure_headers_not_sent("Cannot redirect after HTTP headers have been sent.")
        if not HttpChars.is_safe_field_value(value):
            raise ValueError("Invalid redirect location.")
        self._redirect_location = value

    @property
    def cache(self) -> HttpCachePolicy:
        if self._cache is None:
            self._cache = HttpCachePolicy(self)
        return self._cache

    @property
    def headers(self) -> HttpHeaders:
        return self._headers

    @property
    def cookies(self) -> HttpCookieCollection:
        return self._cookies

    def append_header(self, name: str, value: str | None) -> None:
        self._ensure_headers_not_sent("Server cannot append header after HTTP headers have been sent.")
        HttpResponseWriter.validate_header(name, value)
        low = name.lower()
        if low == "content-type":
            self._content_type = value or ""
            self._content_type_explicit = True
            return
        if low == "cache-control":
            self._cache_control = value
            return
        if low == "location":
            self._redirect_location = value
            return
        self._headers.add(name, value)

    def set_header(self, name: str, value: str | None) -> None:
        self._ensure_headers_not_sent("Server cannot set header after HTTP headers have been sent.")
        HttpResponseWriter.validate_header(name, value)
        low = name.lower()
        if low == "content-type":
            self._content_type = value or ""
            self._content_type_explicit = True
            return
        if low == "location":
            self._redirect_location = value
            return
        self._headers.set(name, value)

    def append_cookie(self, cookie: HttpCookie) -> None:
        self._cookies.add(cookie)

    def set_cookie(self, cookie: HttpCookie) -> None:
        self._cookies.set(cookie)

    # ---------------- behaviour flags ----------------

    @property
    def headers_written(self) -> bool:
        return self._headers_sent

    @property
    def is_client_connected(self) -> bool:
        return self._sink.is_connected

    @property
    def keep_alive(self) -> bool:
        return self._keep_alive

    @property
    def is_completed(self) -> bool:
        return self._completed

    # ---------------- writing ----------------

    def write(self, s: object) -> None:
        if not self._can_write or s is None:
            return
        text = s if isinstance(s, str) else str(s)
        if not text:
            return
        data = text.encode(self._content_encoding)
        self._append_bytes(data)
        self._after_write()

    def binary_write(self, data: bytes | bytearray | memoryview) -> None:
        if data is None:
            raise ValueError("data is required")
        if not self._can_write or len(data) == 0:
            return
        self._append_bytes(bytes(data) if isinstance(data, memoryview) else data)
        self._after_write()

    def write_bytes(self, data: bytes | bytearray, offset: int = 0, count: int | None = None) -> None:
        if data is None:
            raise ValueError("data is required")
        if count is None:
            count = len(data) - offset
        if offset < 0 or count < 0 or offset + count > len(data):
            raise IndexError("offset/count out of range")
        if not self._can_write or count == 0:
            return
        self._append_bytes(bytes(data[offset : offset + count]))
        self._after_write()

    def transmit_file(
        self,
        filename: str | None,
        offset: int | None = None,
        length: int | None = None,
    ) -> bool:
        """
        Two modes matching cshttp:
        - transmit_file(filename): smart file sender (MIME, ETag, Last-Modified, 304, 206/416). Returns bool.
        - transmit_file(filename, offset, length): raw range sender (length=-1 means to EOF). Raises FileNotFoundError if missing.
        """
        if offset is not None:
            if not filename:
                raise ValueError("filename is required")
            try:
                st = os.stat(filename)
            except OSError as ex:
                raise FileNotFoundError(filename) from ex
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(filename)
            file_size = st.st_size
            if offset < 0 or offset > file_size:
                raise ValueError("offset out of range")
            if length is None or length < 0:
                length = file_size - offset
            if offset + length > file_size:
                raise ValueError("length out of range")
            if not self._can_write:
                return True
            self._transmit_raw_file(os.path.abspath(filename), offset, length)
            return True

        # Smart mode
        if not filename or not self._can_write:
            return False
        try:
            st = os.stat(filename)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        if _is_hidden_or_system(st):
            return False

        full_path = os.path.abspath(filename)
        file_size = st.st_size

        # Already buffered or sent output: append the raw file.
        if self._segments or self._headers_sent:
            self._transmit_raw_file(full_path, 0, file_size)
            return True

        from .static_files import MimeTypes, StaticFiles

        is_explicit = self._content_type_explicit
        base_name = os.path.basename(full_path)
        if not is_explicit and base_name.startswith("."):
            return False
        content_type = self._content_type if is_explicit else MimeTypes.get(base_name)
        if content_type is None:
            return False

        ctx = HttpContext.current
        req = ctx.request if ctx is not None else None
        is_read = req is None or req.http_method in ("GET", "HEAD")

        if not is_read and not is_explicit:
            self.status_code = 405
            self.append_header("Allow", "GET, HEAD")
            self.content_type = "text/plain"
            self.write("Method Not Allowed")
            return True

        last_modified = datetime.fromtimestamp(int(st.st_mtime), tz=timezone.utc)
        etag = f'"{st.st_mtime_ns:x}-{file_size:x}"'

        if not is_explicit:
            self._content_type = content_type
            if self._status_code == 200:
                if req is not None and req.query_string["v"] is not None:
                    self._cache_control = "public, max-age=31536000, immutable"
                else:
                    self._cache_control = "public, max-age=3600"

        if not is_read or self._status_code != 200 or self._has_own_file_headers():
            self._transmit_raw_file(full_path, 0, file_size)
            return True

        self.append_header("Accept-Ranges", "bytes")
        self.append_header("ETag", etag)
        self.append_header("Last-Modified", HttpDate.format(last_modified))

        if req is not None and StaticFiles.is_not_modified(req, etag, last_modified):
            self.status_code = 304
            return True

        if req is not None:
            range_hdr = req.head.headers.get("Range")
            if range_hdr is not None and req.http_method == "GET" and StaticFiles.if_range_matches(req, etag, last_modified):
                r_status, start, end = StaticFiles.parse_range(range_hdr, file_size)
                if r_status == 416:
                    self.status_code = 416
                    self.append_header("Content-Range", f"bytes */{file_size}")
                    return True
                if r_status == 206:
                    self.status_code = 206
                    self.append_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self._transmit_raw_file(full_path, start, end - start + 1)
                    return True

        self._transmit_raw_file(full_path, 0, file_size)
        return True

    def _has_own_file_headers(self) -> bool:
        return (
            self._headers.contains("ETag")
            or self._headers.contains("Last-Modified")
            or self._headers.contains("Accept-Ranges")
            or self._headers.contains("Content-Range")
            or self._headers.contains("Content-Length")
        )

    def _transmit_raw_file(self, full_path: str, offset: int, length: int) -> None:
        if length > 0:
            self._segments.append(_Segment(file_path=full_path, file_offset=offset, file_length=length))
        self._after_write()

    # ---------------- control ----------------

    def flush(self) -> None:
        if self._completed:
            return
        self._flush_internal(False)

    def clear(self) -> None:
        self.clear_content()

    def clear_content(self) -> None:
        self._segments.clear()

    def clear_headers(self) -> None:
        self._ensure_headers_not_sent("Server cannot clear headers after HTTP headers have been sent.")
        self._headers.clear()
        self._cookies.clear()
        self._status_code = 200
        self._status_description = None
        self._content_type = "text/html"
        self._content_type_explicit = False
        self._cache_control = "private"
        self._redirect_location = None
        self._cache = None
        self.is_request_being_redirected = False

    def end(self) -> None:
        if not self._completed:
            self._completed = True
            self._flush_internal(True)
        self._ended = True
        raise HttpResponseEndException()

    def redirect(self, url: str, end_response: bool = True) -> None:
        self._redirect_internal(url, end_response, 302)

    def redirect_permanent(self, url: str, end_response: bool = True) -> None:
        self._redirect_internal(url, end_response, 301)

    def complete(self) -> bool:
        """Called by the host after the handler returns. Returns whether the connection can be kept alive."""
        if not self._completed:
            self._completed = True
            self._flush_internal(True)
        return self._keep_alive

    def reset(self) -> None:
        """Discards everything not yet sent and resets status/headers (used by hosts for error pages)."""
        self._ensure_headers_not_sent("Cannot reset the response after HTTP headers have been sent.")
        self.clear_content()
        self.clear_headers()
        self.suppress_content = False
        self.buffer_output = True
        self._ended = False
        self._completed = False
        self._charset = "utf-8"
        self._content_encoding = "utf-8"

    # ---------------- internals ----------------

    @property
    def _can_write(self) -> bool:
        return not self._ended and not self._completed

    def _ensure_headers_not_sent(self, message: str) -> None:
        if self._headers_sent:
            raise HttpException(500, message)

    def _redirect_internal(self, url: str, end_response: bool, status: int) -> None:
        if url is None:
            raise ValueError("url is required")
        self._ensure_headers_not_sent("Cannot redirect after HTTP headers have been sent.")
        if not HttpChars.is_safe_field_value(url):
            raise ValueError("Invalid redirect URL.")
        target = url[1:] if url.startswith("~/") else url
        self.clear_content()
        self.status_code = status
        self._redirect_location = target
        self.is_request_being_redirected = True
        self._content_type = "text/html"
        self.write(
            '<html><head><title>Object moved</title></head><body>\r\n'
            f'<h2>Object moved to <a href="{http_utility.html_attribute_encode(target)}">here</a>.</h2>\r\n'
            "</body></html>\r\n"
        )
        if end_response:
            self.end()

    def _append_bytes(self, data: bytes | bytearray) -> None:
        if not data:
            return
        if self._segments and self._segments[-1].data is not None and isinstance(self._segments[-1].data, bytearray):
            self._segments[-1].data.extend(data)
        else:
            self._segments.append(_Segment(data=bytearray(data)))

    def _after_write(self) -> None:
        if not self.buffer_output:
            self._flush_internal(False)

    def _flush_internal(self, final: bool) -> None:
        if not self._headers_sent:
            self._send_headers(final)
        send = not self._no_body_framing and not self.suppress_content
        if send:
            for seg in self._segments:
                if seg.data is not None:
                    self._send_body(seg.data)
                elif seg.file_path is not None:
                    self._send_file(seg)
        self._segments.clear()
        if final and not self._no_body_framing:
            if self._chunked:
                self._sink.write(HttpResponseWriter.LAST_CHUNK)
            elif self._fixed_length >= 0 and self._body_sent != self._fixed_length:
                self._keep_alive = False
        self._sink.flush()

    def _send_headers(self, final: bool) -> None:
        status_forbids_body = HttpStatus.forbids_body(self._status_code)
        self._no_body_framing = self._is_head or status_forbids_body
        user_length = self._parse_user_content_length()
        keep_alive = self._request_keep_alive
        user_conn = self._headers.get_combined("Connection")
        if user_conn is not None and "close" in user_conn.lower():
            keep_alive = False

        h = HttpHeaders()
        if not self._headers.contains("Date"):
            h.add("Date", HttpDate.format())
        if self.server_header and not self._headers.contains("Server"):
            h.add("Server", self.server_header)
        if not status_forbids_body and self._content_type:
            h.add("Content-Type", self._full_content_type())
        cache_control = self._cache.compose(self._cache_control) if self._cache is not None else self._cache_control
        if cache_control is not None and not self._headers.contains("Cache-Control"):
            h.add("Cache-Control", cache_control)
        if self._redirect_location is not None:
            h.add("Location", self._redirect_location)
        for x in self._headers:
            if x.name.lower() in _FRAMING_HEADERS:
                continue
            h.add(x.name, x.value)
        for i in range(self._cookies.count):
            ck = self._cookies[i]
            if ck is not None:
                h.add("Set-Cookie", ck.to_set_cookie_header())

        fixed_length = -1
        chunked = False
        if status_forbids_body:
            pass
        elif final:
            length = 0 if self.suppress_content else self._buffered_length()
            if self._is_head and length == 0 and user_length >= 0:
                length = user_length
            fixed_length = length
            h.add("Content-Length", str(length))
        elif user_length >= 0:
            fixed_length = user_length
            h.add("Content-Length", str(user_length))
        elif self._http11:
            chunked = True
            h.add("Transfer-Encoding", "chunked")
        else:
            keep_alive = False

        if not keep_alive:
            h.add("Connection", "close")
        elif not self._http11:
            h.add("Connection", "keep-alive")

        head_bytes = HttpResponseWriter.build_head(self._status_code, self._status_description, h)
        self._keep_alive = keep_alive
        self._fixed_length = fixed_length
        self._chunked = chunked
        self._headers_sent = True
        self._sink.write(head_bytes)

    def _parse_user_content_length(self) -> int:
        v = self._headers.get("Content-Length")
        if v is not None:
            s = v.strip()
            if s.isascii() and s.isdigit():
                return int(s)
        return -1

    def _full_content_type(self) -> str:
        ct = self._content_type
        if not self._charset or "charset=" in ct.lower():
            return ct
        low = ct.lower()
        if low.startswith("text/") or "json" in low or "javascript" in low or "xml" in low:
            return f"{ct}; charset={self._charset}"
        return ct

    def _buffered_length(self) -> int:
        return sum(seg.size for seg in self._segments)

    def _send_body(self, data: bytes | bytearray) -> None:
        count = len(data)
        if count <= 0:
            return
        if self._fixed_length >= 0:
            room = self._fixed_length - self._body_sent
            if room <= 0:
                self._keep_alive = False
                return
            if count > room:
                data = data[:room]
                count = room
                self._keep_alive = False
        if self._chunked:
            self._sink.write(HttpResponseWriter.encode_chunk_header(count))
            self._sink.write(data)
            self._sink.write(HttpResponseWriter.CRLF)
        else:
            self._sink.write(data)
        self._body_sent += count

    def _send_file(self, seg: _Segment) -> None:
        assert seg.file_path is not None
        with open(seg.file_path, "rb") as f:
            if seg.file_offset > 0:
                f.seek(seg.file_offset)
            remaining = seg.file_length
            while remaining > 0:
                chunk = f.read(min(_FILE_CHUNK_SIZE, remaining))
                if not chunk:
                    self._keep_alive = False
                    break
                self._send_body(chunk)
                remaining -= len(chunk)


def _is_hidden_or_system(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs:
        hidden = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 2)
        system = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 4)
        return bool(attrs & (hidden | system))
    return False
