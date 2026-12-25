"""Common Tier 2 types: exceptions, settings, connection info, HttpValueCollection, HeaderValue, HttpUrl."""

from __future__ import annotations

import codecs
import ipaddress
from typing import Iterator
from urllib.parse import urlsplit

IPAddr = ipaddress.IPv4Address | ipaddress.IPv6Address


class HttpException(Exception):
    """An exception that carries an HTTP status code."""

    def __init__(self, status_code: int = 500, message: str = "", cause: Exception | None = None) -> None:
        super().__init__(message)
        self._status_code = status_code
        self.message = message
        if cause is not None:
            self.__cause__ = cause

    @property
    def status_code(self) -> int:
        return self._status_code

    def get_http_code(self) -> int:
        return self._status_code


class HttpResponseEndException(Exception):
    """
    Thrown by HttpResponse.end() to stop the handler. The server catches it silently.
    Even if swallowed by a broad except block, HttpResponse ignores further writes after end().
    """

    def __init__(self) -> None:
        super().__init__("Response.end() was called.")


class RequestSettings:
    """Limits applied while interpreting request bodies."""

    __slots__ = ("max_collection_keys", "max_multipart_parts", "max_multipart_header_bytes")

    def __init__(
        self,
        max_collection_keys: int = 1000,
        max_multipart_parts: int = 1000,
        max_multipart_header_bytes: int = 16 * 1024,
    ) -> None:
        self.max_collection_keys = max_collection_keys
        self.max_multipart_parts = max_multipart_parts
        self.max_multipart_header_bytes = max_multipart_header_bytes


SHARED_REQUEST_SETTINGS = RequestSettings()


class RequestConnectionInfo:
    """Network facts about the request, supplied by the server (after trusted-proxy rules)."""

    __slots__ = ("remote_address", "remote_port", "local_address", "local_port", "is_secure", "peer_address")

    def __init__(
        self,
        remote_address: IPAddr | str | None = None,
        remote_port: int = 0,
        local_address: IPAddr | str | None = None,
        local_port: int = 0,
        is_secure: bool = False,
        peer_address: IPAddr | str | None = None,
    ) -> None:
        loopback = ipaddress.IPv4Address("127.0.0.1")
        self.remote_address = self.normalize(remote_address) if remote_address is not None else loopback
        self.remote_port = remote_port
        self.local_address = self.normalize(local_address) if local_address is not None else loopback
        self.local_port = local_port
        self.is_secure = is_secure
        self.peer_address = self.normalize(peer_address) if peer_address is not None else self.remote_address

    @staticmethod
    def normalize(address: IPAddr | str | None) -> IPAddr | None:
        if address is None:
            return None
        if isinstance(address, str):
            try:
                address = ipaddress.ip_address(address)
            except ValueError:
                return None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            return address.ipv4_mapped
        return address


class HttpValueCollection:
    """
    Case-insensitive ordered multi-value collection (matches System.Web NameValueCollection).
    Indexing with col[key] returns comma-joined values or None if absent.
    """

    def __init__(self) -> None:
        self._keys: list[str | None] = []
        self._map: dict[str | None, list[str]] = {}
        self._read_only = False

    @property
    def count(self) -> int:
        return len(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __iter__(self) -> Iterator[str | None]:
        return iter(self._keys)

    @property
    def all_keys(self) -> list[str | None]:
        return list(self._keys)

    def make_read_only(self) -> None:
        self._read_only = True

    def add(self, name: str | None, value: str | None) -> None:
        if self._read_only:
            raise RuntimeError("Collection is read-only.")
        lk = name.lower() if name is not None else None
        vals = self._map.get(lk)
        if vals is None:
            self._keys.append(name)
            self._map[lk] = ["" if value is None else value]
        else:
            vals.append("" if value is None else value)

    def add_collection(self, other: HttpValueCollection) -> None:
        for k in other._keys:
            vals = other.get_values(k)
            if vals:
                for v in vals:
                    self.add(k, v)

    def get_values(self, name: str | None) -> list[str] | None:
        lk = name.lower() if name is not None else None
        vals = self._map.get(lk)
        return list(vals) if vals is not None else None

    def get(self, name: str | None) -> str | None:
        lk = name.lower() if name is not None else None
        vals = self._map.get(lk)
        if not vals:
            return None
        return vals[0] if len(vals) == 1 else ",".join(vals)

    def __getitem__(self, key: str | int | None) -> str | None:
        if isinstance(key, int):
            k = self._keys[key]
            return self.get(k)
        return self.get(key)

    def get_key(self, index: int) -> str | None:
        return self._keys[index]

    def __contains__(self, key: object) -> bool:
        if key is None:
            return None in self._map
        if not isinstance(key, str):
            return False
        return key.lower() in self._map

    def __str__(self) -> str:
        from .http_utility import url_encode

        parts: list[str] = []
        for k in self._keys:
            lk = k.lower() if k is not None else None
            vals = self._map.get(lk)
            enc_k = None if k is None else url_encode(k)
            if not vals:
                if enc_k is not None:
                    parts.append(f"{enc_k}=")
                continue
            for v in vals:
                enc_v = url_encode(v)
                parts.append(f"{enc_k}={enc_v}" if enc_k is not None else enc_v)
        return "&".join(parts)


class HttpUrl:
    """Parsed absolute URL with System.Uri-compatible properties (scheme, host, port, authority)."""

    __slots__ = ("scheme", "host", "port", "path", "query", "_raw")

    def __init__(self, raw: str) -> None:
        self._raw = raw
        parsed = urlsplit(raw)
        self.scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "localhost"
        self.host = host
        default_port = 443 if self.scheme == "https" else 80
        try:
            self.port = parsed.port if parsed.port is not None else default_port
        except ValueError:
            self.port = default_port
        self.path = parsed.path or "/"
        self.query = parsed.query

    @property
    def is_default_port(self) -> bool:
        return (self.scheme == "http" and self.port == 80) or (self.scheme == "https" and self.port == 443)

    @property
    def authority(self) -> str:
        h = f"[{self.host}]" if ":" in self.host else self.host
        return h if self.is_default_port else f"{h}:{self.port}"

    def __str__(self) -> str:
        q = f"?{self.query}" if self.query else ""
        return f"{self.scheme}://{self.authority}{self.path}{q}"

    def __repr__(self) -> str:
        return f"HttpUrl({str(self)!r})"


class HeaderValue:
    """Helpers for structured header values: media types and ;-separated parameters."""

    @staticmethod
    def get_media_type(value: str | None) -> str:
        if not value:
            return ""
        semi = value.find(";")
        return (value if semi < 0 else value[:semi]).strip().lower()

    @staticmethod
    def get_parameter(value: str | None, name: str) -> str | None:
        if not value:
            return None
        target = name.lower()
        n = len(value)
        i = value.find(";")
        while 0 <= i < n:
            i += 1
            while i < n and value[i] in (" ", "\t"):
                i += 1
            name_start = i
            while i < n and value[i] not in ("=", ";"):
                i += 1
            pname = value[name_start:i].strip()
            pvalue: str | None = None
            if i < n and value[i] == "=":
                i += 1
                while i < n and value[i] in (" ", "\t"):
                    i += 1
                if i < n and value[i] == '"':
                    chars: list[str] = []
                    i += 1
                    while i < n and value[i] != '"':
                        if value[i] == "\\" and i + 1 < n:
                            i += 1
                        chars.append(value[i])
                        i += 1
                    pvalue = "".join(chars)
                    while i < n and value[i] != ";":
                        i += 1
                else:
                    v_start = i
                    while i < n and value[i] != ";":
                        i += 1
                    pvalue = value[v_start:i].strip()
            if pname.lower() == target:
                return "" if pvalue is None else pvalue
        return None

    @staticmethod
    def decode_ext_value(ext_value: str | None) -> str | None:
        """Decodes an RFC 8187 ext-value such as UTF-8''na%C3%AFve.txt. Returns None if malformed."""
        if ext_value is None:
            return None
        q1 = ext_value.find("'")
        if q1 < 0:
            return None
        q2 = ext_value.find("'", q1 + 1)
        if q2 < 0:
            return None
        charset = ext_value[:q1].strip() or "utf-8"
        try:
            codecs.lookup(charset)
        except LookupError:
            charset = "utf-8"
        from .url_encoding import PercentDecoder

        return PercentDecoder.decode_str(ext_value[q2 + 1 :], False, charset)
