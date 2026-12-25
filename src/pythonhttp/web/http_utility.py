"""Encoding helpers matching System.Web.HttpUtility / cshttp WebApp encoding functions."""

from __future__ import annotations

from .common import HttpValueCollection
from .url_encoding import PercentDecoder, UrlEncodedParser

_URL_SAFE = frozenset(
    b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.!*()"
)

_HTML_ENTITIES: dict[str, str] = {
    "amp": "&",
    "lt": "<",
    "gt": ">",
    "quot": '"',
    "apos": "'",
    "nbsp": "\u00A0",
    "copy": "\u00A9",
    "reg": "\u00AE",
}


def html_encode(s: object) -> str:
    """Encodes & < > \" ' and chars 160-255 (as &#N;)."""
    if s is None:
        return ""
    text = s if isinstance(s, str) else str(s)
    if not text:
        return text
    out: list[str] | None = None
    for idx, ch in enumerate(text):
        o = ord(ch)
        if ch in "<>\"'&" or (160 <= o < 256):
            if out is None:
                out = [text[:idx]]
            if ch == "<":
                out.append("&lt;")
            elif ch == ">":
                out.append("&gt;")
            elif ch == '"':
                out.append("&quot;")
            elif ch == "'":
                out.append("&#39;")
            elif ch == "&":
                out.append("&amp;")
            else:
                out.append(f"&#{o};")
        elif out is not None:
            out.append(ch)
    return text if out is None else "".join(out)


def html_attribute_encode(s: str | None) -> str:
    """Encodes & \" ' < for use inside quoted attributes."""
    if not s:
        return "" if s is None else s
    return (
        s.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
        .replace("<", "&lt;")
    )


def html_decode(s: str | None) -> str | None:
    if not s or "&" not in s:
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "&":
            semi = s.find(";", i + 1, i + 12)
            if semi > i + 1:
                decoded = _decode_entity(s[i + 1 : semi])
                if decoded is not None:
                    out.append(decoded)
                    i = semi + 1
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _decode_entity(entity: str) -> str | None:
    if entity.startswith("#"):
        try:
            if len(entity) > 1 and entity[1] in ("x", "X"):
                code = int(entity[2:], 16)
            else:
                code = int(entity[1:], 10)
        except ValueError:
            return None
        if code < 0 or code > 0x10FFFF or (0xD800 <= code <= 0xDFFF):
            return None
        return chr(code)
    return _HTML_ENTITIES.get(entity)


def url_encode(s: str | None, encoding: str = "utf-8") -> str | None:
    """Space becomes '+'; safe chars are letters, digits and - _ . ! * ( ); others %xx (lower-case hex)."""
    if s is None:
        return None
    raw = s.encode(encoding or "utf-8")
    out: list[str] = []
    for b in raw:
        if b in _URL_SAFE:
            out.append(chr(b))
        elif b == 32:
            out.append("+")
        else:
            out.append(f"%{b:02x}")
    return "".join(out)


def url_path_encode(s: str | None) -> str | None:
    """Encodes spaces as %20 and non-ASCII as UTF-8 escapes in the path part only."""
    if not s:
        return s
    q = s.find("?")
    path = s if q < 0 else s[:q]
    out: list[str] = []
    for b in path.encode("utf-8"):
        if b <= 0x20 or b >= 0x7F:
            out.append(f"%{b:02x}")
        else:
            out.append(chr(b))
    if q >= 0:
        out.append(s[q:])
    return "".join(out)


def url_decode(s: str | None, encoding: str = "utf-8") -> str | None:
    return PercentDecoder.decode_str(s, True, encoding)


def parse_query_string(query: str, encoding: str = "utf-8") -> HttpValueCollection:
    if query is None:
        raise ValueError("query is required")
    c = HttpValueCollection()
    if query.startswith("?"):
        query = query[1:]
    UrlEncodedParser.parse_str(query, c, encoding, 0)
    return c


def javascript_string_encode(value: str | None, add_double_quotes: bool = False) -> str:
    """Escapes a string for a JavaScript string literal; HTML-sensitive chars become \\uXXXX."""
    out: list[str] = []
    if add_double_quotes:
        out.append('"')
    if value:
        for ch in value:
            if ch == '"':
                out.append('\\"')
            elif ch == "\\":
                out.append("\\\\")
            elif ch == "\b":
                out.append("\\b")
            elif ch == "\f":
                out.append("\\f")
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            elif ch in ("'", "<", ">", "&") or ord(ch) < 0x20 or ch in ("\u2028", "\u2029"):
                out.append(f"\\u{ord(ch):04x}")
            else:
                out.append(ch)
    if add_double_quotes:
        out.append('"')
    return "".join(out)
