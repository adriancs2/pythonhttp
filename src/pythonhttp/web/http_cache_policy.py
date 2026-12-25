"""HttpCachePolicy (Response.cache) builder for Cache-Control and validator headers."""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import IntEnum
from typing import TYPE_CHECKING

from ..core.http_chars import HttpChars
from ..core.http_response_writer import HttpDate

if TYPE_CHECKING:
    from .http_response import HttpResponse


class HttpCacheability(IntEnum):
    NO_CACHE = 1
    PRIVATE = 2
    SERVER = 3
    SERVER_AND_NO_CACHE = 3
    PUBLIC = 4
    SERVER_AND_PRIVATE = 5


class HttpCachePolicy:
    """
    Subset of System.Web.HttpCachePolicy (Response.cache). Calls build the Cache-Control header;
    Expires / Last-Modified / ETag become ordinary response headers.
    """

    def __init__(self, response: HttpResponse) -> None:
        self._response = response
        self._cacheability: HttpCacheability | None = None
        self._max_age: timedelta | None = None
        self._proxy_max_age: timedelta | None = None
        self._no_store = False
        self._must_revalidate = False
        self._extensions: list[str] = []
        self.is_modified = False

    def set_cacheability(self, cacheability: HttpCacheability) -> None:
        self._cacheability = cacheability
        self.is_modified = True

    def set_max_age(self, delta: timedelta | float) -> None:
        td = delta if isinstance(delta, timedelta) else timedelta(seconds=delta)
        if td < timedelta(0):
            raise ValueError("delta must be non-negative")
        self._max_age = td
        self.is_modified = True

    def set_proxy_max_age(self, delta: timedelta | float) -> None:
        td = delta if isinstance(delta, timedelta) else timedelta(seconds=delta)
        if td < timedelta(0):
            raise ValueError("delta must be non-negative")
        self._proxy_max_age = td
        self.is_modified = True

    def set_no_store(self) -> None:
        self._no_store = True
        self.is_modified = True

    def set_revalidation(self, _unused: int = 0) -> None:
        self._must_revalidate = True
        self.is_modified = True

    def append_cache_extension(self, extension: str) -> None:
        if not HttpChars.is_safe_field_value(extension):
            raise ValueError("Invalid cache extension.")
        self._extensions.append(extension)
        self.is_modified = True

    def set_expires(self, date: datetime) -> None:
        self._response.set_header("Expires", HttpDate.format(date))

    def set_last_modified(self, date: datetime) -> None:
        self._response.set_header("Last-Modified", HttpDate.format(date))

    def set_etag(self, etag: str) -> None:
        self._response.set_header("ETag", etag)

    def set_no_server_caching(self) -> None:
        pass

    def set_no_transforms(self) -> None:
        self.append_cache_extension("no-transform")

    def compose(self, base_value: str | None) -> str | None:
        if not self.is_modified:
            return base_value
        parts: list[str] = []
        if self._cacheability is not None:
            if self._cacheability == HttpCacheability.NO_CACHE:
                parts.append("no-cache")
            elif self._cacheability in (HttpCacheability.PRIVATE, HttpCacheability.SERVER_AND_PRIVATE):
                parts.append("private")
            elif self._cacheability == HttpCacheability.PUBLIC:
                parts.append("public")
            else:
                parts.append("no-cache")
        elif base_value:
            parts.append(base_value)
        if self._no_store:
            parts.append("no-store")
        if self._must_revalidate:
            parts.append("must-revalidate")
        if self._max_age is not None:
            parts.append(f"max-age={int(self._max_age.total_seconds())}")
        if self._proxy_max_age is not None:
            parts.append(f"s-maxage={int(self._proxy_max_age.total_seconds())}")
        parts.extend(self._extensions)
        return ", ".join(parts) if parts else None
