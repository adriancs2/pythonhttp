"""Byte-level percent-decoding and application/x-www-form-urlencoded parser."""

from __future__ import annotations

from ..core.http_chars import HttpChars
from .common import HttpException, HttpValueCollection


class PercentDecoder:
    """
    Percent-decoding at the byte level, then charset decoding. Invalid escapes such as
    '%zz' or a trailing '%' are kept literally (System.Web behaviour); they never throw.
    """

    @staticmethod
    def decode_str(value: str | None, plus_as_space: bool = False, encoding: str = "utf-8") -> str | None:
        if not value:
            return value
        if "%" not in value and (not plus_as_space or "+" not in value):
            return value
        raw = value.encode("utf-8")
        return PercentDecoder.decode_bytes(raw, 0, len(raw), plus_as_space, encoding)

    @staticmethod
    def decode_bytes(
        data: bytes | bytearray,
        offset: int = 0,
        count: int | None = None,
        plus_as_space: bool = False,
        encoding: str = "utf-8",
    ) -> str:
        if count is None:
            count = len(data) - offset
        if count <= 0:
            return ""
        end = offset + count
        if not encoding:
            encoding = "utf-8"

        # Fast path: no '%' and (no '+' or not plus_as_space)
        has_pct = data.find(37, offset, end) >= 0  # b'%'
        has_plus = plus_as_space and data.find(43, offset, end) >= 0  # b'+'
        if not has_pct and not has_plus:
            return bytes(data[offset:end]).decode(encoding, errors="replace")

        out = bytearray()
        i = offset
        while i < end:
            b = data[i]
            if b == 37 and i + 2 < end:
                h1 = HttpChars.hex_value(data[i + 1])
                h2 = HttpChars.hex_value(data[i + 2])
                if h1 >= 0 and h2 >= 0:
                    out.append((h1 << 4) | h2)
                    i += 3
                    continue
            if plus_as_space and b == 43:
                out.append(32)
                i += 1
                continue
            out.append(b)
            i += 1
        return out.decode(encoding, errors="replace")


class UrlEncodedParser:
    """
    application/x-www-form-urlencoded and query-string parsing with System.Web semantics:
    a segment without '=' is added with a None key; duplicates are kept in order.
    """

    @staticmethod
    def parse_str(
        text: str | None,
        target: HttpValueCollection,
        encoding: str = "utf-8",
        max_keys: int = 0,
    ) -> None:
        if not text:
            return
        raw = text.encode("utf-8")
        UrlEncodedParser.parse_bytes(raw, 0, len(raw), target, encoding, max_keys)

    @staticmethod
    def parse_bytes(
        data: bytes | bytearray,
        offset: int,
        count: int,
        target: HttpValueCollection,
        encoding: str = "utf-8",
        max_keys: int = 0,
    ) -> None:
        if count <= 0:
            return
        if not encoding:
            encoding = "utf-8"
        end = offset + count
        i = offset
        while i < end:
            amp = data.find(38, i, end)  # b'&'
            seg_end = end if amp < 0 else amp
            eq = data.find(61, i, seg_end)  # b'='
            if eq >= 0:
                name: str | None = PercentDecoder.decode_bytes(data, i, eq - i, True, encoding)
                value = PercentDecoder.decode_bytes(data, eq + 1, seg_end - eq - 1, True, encoding)
            else:
                name = None
                value = PercentDecoder.decode_bytes(data, i, seg_end - i, True, encoding)
            _add_checked(target, name, value, max_keys)
            if amp == end - 1:
                _add_checked(target, None, "", max_keys)
            i = seg_end + 1


def _add_checked(target: HttpValueCollection, name: str | None, value: str, max_keys: int) -> None:
    if max_keys > 0 and target.count >= max_keys and target.get_values(name) is None:
        raise HttpException(400, f"The request contains more than {max_keys} form or query keys.")
    target.add(name, value)
