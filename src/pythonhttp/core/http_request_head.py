"""Request-head models, enums, and parse result structures."""

from __future__ import annotations

from enum import Enum

from .http_headers import HttpHeaders


class HttpParseStatus(Enum):
    NEED_MORE_DATA = 0
    COMPLETE = 1
    ERROR = 2


class HttpParseResult:
    """Outcome of HttpRequestParser.parse_head."""

    __slots__ = ("status", "consumed", "error_status_code", "error_message")

    def __init__(
        self,
        status: HttpParseStatus,
        consumed: int = 0,
        error_status_code: int = 0,
        error_message: str | None = None,
    ) -> None:
        self.status = status
        self.consumed = consumed
        self.error_status_code = error_status_code
        self.error_message = error_message

    @classmethod
    def complete(cls, consumed: int) -> HttpParseResult:
        return cls(HttpParseStatus.COMPLETE, consumed, 0, None)

    @classmethod
    def error(cls, status_code: int, message: str) -> HttpParseResult:
        return cls(HttpParseStatus.ERROR, 0, status_code, message)

    def __str__(self) -> str:
        if self.status == HttpParseStatus.ERROR:
            return f"Error {self.error_status_code}: {self.error_message}"
        return self.status.name

    def __repr__(self) -> str:
        return f"HttpParseResult({self.status}, consumed={self.consumed}, error={self.error_status_code})"


NEED_MORE_DATA = HttpParseResult(HttpParseStatus.NEED_MORE_DATA, 0, 0, None)


class HttpBodyKind(Enum):
    NONE = 0
    CONTENT_LENGTH = 1
    CHUNKED = 2


class RequestTargetForm(Enum):
    ORIGIN = 0
    ABSOLUTE = 1
    ASTERISK = 2


class HttpRequestHead:
    """The parsed request line and headers, plus the body framing decision."""

    __slots__ = (
        "method",
        "target",
        "target_form",
        "path",
        "query",
        "version_major",
        "version_minor",
        "headers",
        "host",
        "body_kind",
        "content_length",
        "keep_alive",
        "expect_continue",
    )

    def __init__(
        self,
        method: str = "GET",
        target: str = "/",
        target_form: RequestTargetForm = RequestTargetForm.ORIGIN,
        path: str = "/",
        query: str | None = None,
        version_major: int = 1,
        version_minor: int = 1,
        headers: HttpHeaders | None = None,
        host: str = "",
        body_kind: HttpBodyKind = HttpBodyKind.NONE,
        content_length: int = 0,
        keep_alive: bool = True,
        expect_continue: bool = False,
    ) -> None:
        self.method = method
        self.target = target
        self.target_form = target_form
        self.path = path
        self.query = query
        self.version_major = version_major
        self.version_minor = version_minor
        self.headers = headers if headers is not None else HttpHeaders()
        self.host = host
        self.body_kind = body_kind
        self.content_length = content_length
        self.keep_alive = keep_alive
        self.expect_continue = expect_continue

    @property
    def version(self) -> str:
        return "HTTP/1.0" if self.version_minor == 0 else "HTTP/1.1"

    @property
    def is_head(self) -> bool:
        return self.method == "HEAD"
