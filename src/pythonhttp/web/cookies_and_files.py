"""RFC 6265 cookies and zero-copy uploaded file abstractions."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from enum import IntEnum
from typing import Iterator


class SameSiteMode(IntEnum):
    UNSPECIFIED = -1
    NONE = 0
    LAX = 1
    STRICT = 2


class HttpCookie:
    """HTTP cookie for request parsing and Set-Cookie header serialization."""

    def __init__(
        self,
        name: str,
        value: str = "",
        *,
        path: str = "/",
        domain: str | None = None,
        expires: datetime | None = None,
        http_only: bool = False,
        secure: bool = False,
        same_site: SameSiteMode = SameSiteMode.UNSPECIFIED,
    ) -> None:
        self.name = name
        self.value = value
        self.path = path
        self.domain = domain
        self.expires = expires
        self.http_only = http_only
        self.secure = secure
        self.same_site = same_site

    def to_set_cookie_header(self) -> str:
        """Serializes as a Set-Cookie header value. Raises ValueError on header injection."""
        if not self.name:
            raise ValueError("Cookie name is required.")
        _check_cookie_part(self.name, "name", True)
        _check_cookie_part(self.value, "value", False)
        _check_cookie_part(self.path, "path", False)
        _check_cookie_part(self.domain, "domain", False)

        parts = [f"{self.name}={'' if self.value is None else self.value}"]
        if self.expires is not None:
            dt = self.expires
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
            months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
            exp = (
                f"{days[dt.weekday()]}, {dt.day:02d}-{months[dt.month - 1]}-{dt.year:04d} "
                f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d} GMT"
            )
            parts.append(f"expires={exp}")
        if self.domain:
            parts.append(f"domain={self.domain}")
        if self.path:
            parts.append(f"path={self.path}")
        if self.secure:
            parts.append("secure")
        if self.http_only:
            parts.append("HttpOnly")
        if self.same_site == SameSiteMode.NONE:
            parts.append("SameSite=None")
        elif self.same_site == SameSiteMode.LAX:
            parts.append("SameSite=Lax")
        elif self.same_site == SameSiteMode.STRICT:
            parts.append("SameSite=Strict")
        return "; ".join(parts)

    def __str__(self) -> str:
        return f"{self.name}={self.value}"


def _check_cookie_part(s: str | None, what: str, is_name: bool) -> None:
    if s is None:
        return
    for ch in s:
        o = ord(ch)
        if o < 0x20 or o == 0x7F or ch == ";" or (is_name and ch in ("=", " ", ",")):
            raise ValueError(f"Invalid character in cookie {what}.")


class HttpCookieCollection:
    """
    Ordered cookie collection with case-insensitive name lookup.
    Iterating yields cookie names (matching System.Web / cshttp).
    """

    def __init__(self) -> None:
        self._list: list[HttpCookie] = []

    @property
    def count(self) -> int:
        return len(self._list)

    def __len__(self) -> int:
        return len(self._list)

    def __getitem__(self, key: int | str) -> HttpCookie | None:
        if isinstance(key, int):
            return self._list[key]
        return self.get(key)

    def add(self, cookie: HttpCookie) -> None:
        if cookie is None:
            raise ValueError("cookie is required")
        self._list.append(cookie)

    def set(self, cookie: HttpCookie) -> None:
        if cookie is None:
            raise ValueError("cookie is required")
        low = cookie.name.lower()
        for i, existing in enumerate(self._list):
            if existing.name.lower() == low:
                self._list[i] = cookie
                return
        self._list.append(cookie)

    def get(self, name: str) -> HttpCookie | None:
        low = name.lower()
        for c in self._list:
            if c.name.lower() == low:
                return c
        return None

    def remove(self, name: str) -> None:
        low = name.lower()
        self._list = [c for c in self._list if c.name.lower() != low]

    def clear(self) -> None:
        self._list.clear()

    @property
    def all_keys(self) -> list[str]:
        return [c.name for c in self._list]

    def __iter__(self) -> Iterator[str]:
        return iter(self.all_keys)

    @staticmethod
    def parse_into(header: str | None, target: HttpCookieCollection) -> None:
        """Parses a Cookie request header ('a=1; b=2'). Values are kept raw (not URL-decoded)."""
        if not header:
            return
        for part in header.split(";"):
            p = part.strip()
            if not p:
                continue
            eq = p.find("=")
            if eq < 0:
                target.add(HttpCookie("", p))
            else:
                target.add(HttpCookie(p[:eq].strip(), p[eq + 1 :].strip()))


class HttpPostedFile:
    """An uploaded file backed by a memoryview slice over the request body (zero-copy)."""

    def __init__(
        self,
        file_name: str,
        content_type: str,
        data: bytes | bytearray | memoryview,
        offset: int,
        length: int,
    ) -> None:
        self.file_name = file_name or ""
        self.content_type = content_type or ""
        self._view = memoryview(data)[offset : offset + length]
        self._length = length
        self._stream: io.BytesIO | None = None

    @property
    def content_length(self) -> int:
        return self._length

    @property
    def input_stream(self) -> io.BytesIO:
        if self._stream is None:
            self._stream = io.BytesIO(self._view)
        return self._stream

    def save_as(self, filename: str) -> None:
        with open(filename, "wb") as f:
            f.write(self._view)

    def to_bytes(self) -> bytes:
        return bytes(self._view)


class HttpFileCollection:
    """Ordered collection of uploaded files with case-insensitive field name lookup."""

    def __init__(self) -> None:
        self._list: list[tuple[str, HttpPostedFile]] = []

    @property
    def count(self) -> int:
        return len(self._list)

    def __len__(self) -> int:
        return len(self._list)

    def __getitem__(self, key: int | str) -> HttpPostedFile | None:
        if isinstance(key, int):
            return self._list[key][1]
        return self.get(key)

    def add(self, name: str, file: HttpPostedFile) -> None:
        self._list.append((name, file))

    def get(self, name: str) -> HttpPostedFile | None:
        low = name.lower()
        for k, f in self._list:
            if k.lower() == low:
                return f
        return None

    def get_multiple(self, name: str) -> list[HttpPostedFile]:
        low = name.lower()
        return [f for k, f in self._list if k.lower() == low]

    def get_key(self, index: int) -> str:
        return self._list[index][0]

    @property
    def all_keys(self) -> list[str]:
        return [k for k, _ in self._list]
