"""Ordered HTTP header list with case-insensitive lookup and canonical header interning."""

from __future__ import annotations

from typing import Iterator


class HttpHeader:
    """One header field as received or to be sent."""

    __slots__ = ("name", "value")

    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = value

    def __str__(self) -> str:
        return f"{self.name}: {self.value}"

    def __repr__(self) -> str:
        return f"HttpHeader({self.name!r}, {self.value!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, HttpHeader):
            return NotImplemented
        return self.name == other.name and self.value == other.value


class HttpHeaders:
    """
    Ordered header list with case-insensitive lookup. Duplicates are kept in order,
    which matters for Set-Cookie and for detecting request-smuggling attempts.
    """

    __slots__ = ("_list",)

    def __init__(self) -> None:
        self._list: list[HttpHeader] = []

    @property
    def count(self) -> int:
        return len(self._list)

    def __len__(self) -> int:
        return len(self._list)

    def __getitem__(self, key: int | str) -> HttpHeader | str | None:
        if isinstance(key, int):
            return self._list[key]
        return self.get_combined(key)

    def __iter__(self) -> Iterator[HttpHeader]:
        return iter(self._list)

    def add(self, name: str, value: str | None) -> None:
        if name is None:
            raise ValueError("name is required")
        self._list.append(HttpHeader(name, "" if value is None else value))

    def get(self, name: str) -> str | None:
        """First value for the name, or None."""
        low = name.lower()
        for h in self._list:
            if h.name.lower() == low:
                return h.value
        return None

    def get_combined(self, name: str) -> str | None:
        """All values joined with ', ' (RFC 9110 list semantics), or None if absent."""
        low = name.lower()
        result: str | None = None
        for h in self._list:
            if h.name.lower() == low:
                result = h.value if result is None else f"{result}, {h.value}"
        return result

    def get_all(self, name: str) -> list[str]:
        low = name.lower()
        return [h.value for h in self._list if h.name.lower() == low]

    def contains(self, name: str) -> bool:
        low = name.lower()
        for h in self._list:
            if h.name.lower() == low:
                return True
        return False

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        return self.contains(name)

    def count_of(self, name: str) -> int:
        low = name.lower()
        n = 0
        for h in self._list:
            if h.name.lower() == low:
                n += 1
        return n

    def set(self, name: str, value: str | None) -> None:
        """Removes every header with the name, then adds one."""
        self.remove(name)
        self.add(name, value)

    def remove(self, name: str) -> bool:
        low = name.lower()
        before = len(self._list)
        self._list = [h for h in self._list if h.name.lower() != low]
        return len(self._list) < before

    def clear(self) -> None:
        self._list.clear()


class KnownHeaders:
    """Canonical strings for common header names, keyed by lowercase ASCII bytes."""

    _NAMES = (
        "Host", "Connection", "Content-Length", "Content-Type", "Transfer-Encoding",
        "Accept", "Accept-Encoding", "Accept-Language", "User-Agent", "Cookie", "Referer",
        "Origin", "Cache-Control", "Pragma", "Upgrade-Insecure-Requests", "If-None-Match",
        "If-Modified-Since", "If-Range", "Range", "Expect", "Authorization", "Sec-Fetch-Site",
        "Sec-Fetch-Mode", "Sec-Fetch-Dest", "Sec-Fetch-User", "Sec-Ch-Ua", "Sec-Ch-Ua-Mobile",
        "Sec-Ch-Ua-Platform", "X-Requested-With", "X-Forwarded-For", "X-Forwarded-Proto",
        "X-Forwarded-Host", "Priority", "DNT", "TE", "Keep-Alive", "Content-Disposition",
    )
    _MAP: dict[bytes, str] = {n.lower().encode("ascii"): n for n in _NAMES}

    @classmethod
    def find(cls, raw_name: bytes) -> str | None:
        return cls._MAP.get(raw_name.lower())
