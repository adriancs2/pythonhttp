"""Character classes from RFC 9110 / RFC 9112 and parser options."""

from __future__ import annotations

# RFC 9110 Section 5.6.2: tchar = "!" / "#" / "$" / "%" / "&" / "'" / "*" / "+" / "-" / "." /
# "^" / "_" / "`" / "|" / "~" / DIGIT / ALPHA
_TOKEN_BYTES = bytes(
    list(range(ord("0"), ord("9") + 1))
    + list(range(ord("a"), ord("z") + 1))
    + list(range(ord("A"), ord("Z") + 1))
    + [ord(c) for c in "!#$%&'*+-.^_`|~"]
)
_TOKEN_SET = frozenset(_TOKEN_BYTES)

# field-vchar / obs-text / SP / HTAB. Rejects NUL, CR, LF and other controls (0x00-0x08, 0x0A-0x1F, 0x7F).
_FIELD_VALUE_BYTES = bytes([9] + list(range(0x20, 0x7F)) + list(range(0x80, 0x100)))

# Request-target bytes: visible, no space or control. Raw non-ASCII bytes are tolerated.
_TARGET_BYTES = bytes(list(range(0x21, 0x7F)) + list(range(0x80, 0x100)))

# Valid Host header characters (RFC 3986 reg-name / IP-literal / port).
_HOST_BYTES = bytes(
    list(range(ord("a"), ord("z") + 1))
    + list(range(ord("A"), ord("Z") + 1))
    + list(range(ord("0"), ord("9") + 1))
    + [ord(c) for c in "-._~!$&'()*+,;=:[]%"]
)

_HEX_TABLE = [-1] * 256
for _c in range(ord("0"), ord("9") + 1):
    _HEX_TABLE[_c] = _c - ord("0")
for _c in range(ord("a"), ord("f") + 1):
    _HEX_TABLE[_c] = _c - ord("a") + 10
for _c in range(ord("A"), ord("F") + 1):
    _HEX_TABLE[_c] = _c - ord("A") + 10


class HttpChars:
    """Character classes from RFC 9110 / RFC 9112."""

    TOKEN_BYTES = _TOKEN_BYTES
    FIELD_VALUE_BYTES = _FIELD_VALUE_BYTES
    TARGET_BYTES = _TARGET_BYTES
    HOST_BYTES = _HOST_BYTES

    @staticmethod
    def is_token_byte(b: int) -> bool:
        return b in _TOKEN_SET

    @staticmethod
    def is_token_bytes(data: bytes | bytearray) -> bool:
        if not data:
            return False
        return not data.translate(None, _TOKEN_BYTES)

    @staticmethod
    def is_token(s: str | None) -> bool:
        if not s:
            return False
        try:
            b = s.encode("ascii")
        except UnicodeEncodeError:
            return False
        return not b.translate(None, _TOKEN_BYTES)

    @staticmethod
    def is_field_value_byte(b: int) -> bool:
        return b == 9 or (0x20 <= b != 0x7F)

    @staticmethod
    def is_field_value_bytes(data: bytes | bytearray) -> bool:
        return not data.translate(None, _FIELD_VALUE_BYTES)

    @staticmethod
    def is_target_byte(b: int) -> bool:
        return b > 0x20 and b != 0x7F

    @staticmethod
    def is_target_bytes(data: bytes | bytearray) -> bool:
        return not data.translate(None, _TARGET_BYTES)

    @staticmethod
    def is_valid_host_bytes(data: bytes | bytearray) -> bool:
        return not data.translate(None, _HOST_BYTES)

    @staticmethod
    def is_valid_host(s: str) -> bool:
        try:
            b = s.encode("ascii")
        except UnicodeEncodeError:
            return False
        return not b.translate(None, _HOST_BYTES)

    @staticmethod
    def is_safe_field_value(s: str | None) -> bool:
        if s is None:
            return True
        for ch in s:
            o = ord(ch)
            if o == 9:
                continue
            if o < 0x20 or o == 0x7F:
                return False
        return True

    @staticmethod
    def hex_value(b: int) -> int:
        if 0 <= b < 256:
            return _HEX_TABLE[b]
        return -1


class ParserOptions:
    """Limits and strictness switches for the request parser."""

    __slots__ = (
        "max_request_line_length",
        "max_header_bytes",
        "max_header_count",
        "allow_bare_lf",
    )

    def __init__(
        self,
        max_request_line_length: int = 8 * 1024,
        max_header_bytes: int = 32 * 1024,
        max_header_count: int = 100,
        allow_bare_lf: bool = False,
    ) -> None:
        self.max_request_line_length = max_request_line_length
        self.max_header_bytes = max_header_bytes
        self.max_header_count = max_header_count
        self.allow_bare_lf = allow_bare_lf


SHARED_PARSER_OPTIONS = ParserOptions()
