"""HTTP status phrases, IMF-fixdate formatting/parsing, and response head/chunk serialization."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from typing import BinaryIO

from .http_chars import HttpChars
from .http_headers import HttpHeaders


class HttpStatus:
    _PHRASES: dict[int, str] = {
        100: "Continue", 101: "Switching Protocols",
        200: "OK", 201: "Created", 202: "Accepted", 203: "Non-Authoritative Information",
        204: "No Content", 205: "Reset Content", 206: "Partial Content",
        300: "Multiple Choices", 301: "Moved Permanently", 302: "Found", 303: "See Other",
        304: "Not Modified", 307: "Temporary Redirect", 308: "Permanent Redirect",
        400: "Bad Request", 401: "Unauthorized", 402: "Payment Required", 403: "Forbidden",
        404: "Not Found", 405: "Method Not Allowed", 406: "Not Acceptable", 408: "Request Timeout",
        409: "Conflict", 410: "Gone", 411: "Length Required", 412: "Precondition Failed",
        413: "Content Too Large", 414: "URI Too Long", 415: "Unsupported Media Type",
        416: "Range Not Satisfiable", 417: "Expectation Failed", 421: "Misdirected Request",
        422: "Unprocessable Content", 426: "Upgrade Required", 428: "Precondition Required",
        429: "Too Many Requests", 431: "Request Header Fields Too Large",
        500: "Internal Server Error", 501: "Not Implemented", 502: "Bad Gateway",
        503: "Service Unavailable", 504: "Gateway Timeout", 505: "HTTP Version Not Supported",
    }

    @classmethod
    def get_reason_phrase(cls, status_code: int) -> str:
        phrase = cls._PHRASES.get(status_code)
        if phrase is not None:
            return phrase
        return f"Status {status_code}" if 100 <= status_code < 600 else "Unknown"

    @staticmethod
    def forbids_body(status_code: int) -> bool:
        """1xx, 204 and 304 responses never carry a body or body framing."""
        return (100 <= status_code < 200) or status_code == 204 or status_code == 304


class HttpDate:
    """IMF-fixdate formatting and parsing (RFC 9110 Section 5.6.7)."""

    @staticmethod
    def format(value: datetime | None = None) -> str:
        if value is None:
            value = datetime.now(timezone.utc)
        elif value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return format_datetime(value, usegmt=True)

    @staticmethod
    def try_parse(value: str | None) -> datetime | None:
        if not value:
            return None
        s = value.strip()
        if not s:
            return None
        try:
            dt = parsedate_to_datetime(s)
        except (TypeError, ValueError, IndexError):
            return None
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)


def _to_latin1_bytes(s: str) -> bytes:
    """Encodes chars to bytes 1:1; chars above 0xFF become '?'."""
    return s.encode("latin-1", errors="replace")


class HttpResponseWriter:
    """Serializes response heads and chunk framing. Refuses header injection."""

    CRLF = b"\r\n"
    LAST_CHUNK = b"0\r\n\r\n"
    CONTINUE_100 = b"HTTP/1.1 100 Continue\r\n\r\n"

    @staticmethod
    def validate_header(name: str, value: str | None) -> None:
        if not HttpChars.is_token(name):
            raise ValueError(f"Invalid header name: {name}")
        if not HttpChars.is_safe_field_value(value):
            raise ValueError(f"Header value for '{name}' contains control characters (CR/LF injection).")

    @staticmethod
    def build_head(status_code: int, reason_phrase: str | None, headers: HttpHeaders | None) -> bytes:
        """Builds 'HTTP/1.1 code reason\\r\\n' + headers + '\\r\\n' as Latin-1 bytes."""
        if status_code < 100 or status_code > 999:
            raise ValueError("status_code must be between 100 and 999")
        reason = reason_phrase if reason_phrase else HttpStatus.get_reason_phrase(status_code)
        if not HttpChars.is_safe_field_value(reason):
            raise ValueError("Reason phrase contains control characters.")
        parts = [f"HTTP/1.1 {status_code} {reason}\r\n"]
        if headers is not None:
            for h in headers:
                HttpResponseWriter.validate_header(h.name, h.value)
                parts.append(f"{h.name}: {h.value}\r\n")
        parts.append("\r\n")
        return _to_latin1_bytes("".join(parts))

    @staticmethod
    def encode_chunk_header(length: int) -> bytes:
        if length <= 0:
            raise ValueError("length must be positive")
        return f"{length:x}\r\n".encode("ascii")

    @staticmethod
    def write_chunk(stream: BinaryIO, data: bytes | bytearray | memoryview) -> None:
        if not data:
            return
        stream.write(HttpResponseWriter.encode_chunk_header(len(data)))
        stream.write(data)
        stream.write(HttpResponseWriter.CRLF)
