"""Strict, resumable HTTP/1.x request-head parser (RFC 9112)."""

from __future__ import annotations

from .http_chars import HttpChars, ParserOptions, SHARED_PARSER_OPTIONS
from .http_headers import HttpHeaders, KnownHeaders
from .http_request_head import (
    HttpBodyKind,
    HttpParseResult,
    HttpRequestHead,
    NEED_MORE_DATA,
    RequestTargetForm,
)

_CR = 13
_LF = 10
_SP = 32
_HTAB = 9
_COLON = ord(":")

_KNOWN_METHODS: dict[bytes, str] = {
    b"GET": "GET",
    b"PUT": "PUT",
    b"POST": "POST",
    b"HEAD": "HEAD",
    b"PATCH": "PATCH",
    b"DELETE": "DELETE",
    b"OPTIONS": "OPTIONS",
    b"CONNECT": "CONNECT",
}


class HttpRequestParser:
    """
    Strict, resumable HTTP/1.x request-head parser.

    Smuggling defences: CRLF required (bare LF optional), bare CR rejected, obs-fold
    rejected, whitespace before ':' rejected, Content-Length + Transfer-Encoding
    rejected, conflicting Content-Length rejected, final coding must be chunked,
    exactly one Host in HTTP/1.1.
    """

    @staticmethod
    def parse_head(
        buffer: bytes | bytearray,
        offset: int = 0,
        count: int | None = None,
        options: ParserOptions | None = None,
    ) -> tuple[HttpParseResult, HttpRequestHead | None]:
        if buffer is None:
            raise ValueError("buffer is required")
        buf_len = len(buffer)
        if count is None:
            count = buf_len - offset
        if offset < 0 or count < 0 or offset + count > buf_len:
            raise IndexError("offset/count out of range")

        opt = options if options is not None else SHARED_PARSER_OPTIONS
        end = offset + count

        # RFC 9112 2.2: ignore leading empty lines before the request line (up to 8).
        pos = offset
        empties = 0
        while True:
            if pos >= end:
                return NEED_MORE_DATA, None
            b = buffer[pos]
            if b == _CR:
                if pos + 1 >= end:
                    return NEED_MORE_DATA, None
                if buffer[pos + 1] != _LF:
                    return HttpParseResult.error(400, "Bare CR in request."), None
                pos += 2
            elif b == _LF:
                if not opt.allow_bare_lf:
                    return HttpParseResult.error(400, "Bare LF line terminator."), None
                pos += 1
            else:
                break
            empties += 1
            if empties > 8:
                return HttpParseResult.error(400, "Too many empty lines before the request line."), None

        head_start = pos
        available = end - head_start

        # Locate the request line end without scanning past its limit.
        first_lf = buffer.find(_LF, head_start, head_start + min(available, opt.max_request_line_length + 2))
        if first_lf < 0:
            if available > opt.max_request_line_length + 1:
                return HttpParseResult.error(414, "Request line too long."), None
            return NEED_MORE_DATA, None

        # Locate the blank line that ends the head.
        max_end = head_start + opt.max_header_bytes
        p = first_lf + 1
        while True:
            if p >= end:
                return _need_more_or_too_large(end, max_end), None
            c = buffer[p]
            if c == _LF:
                head_end = p + 1
                break
            if c == _CR:
                if p + 1 >= end:
                    return _need_more_or_too_large(end, max_end), None
                if buffer[p + 1] == _LF:
                    head_end = p + 2
                    break
            search_end = min(end, max_end)
            lf = buffer.find(_LF, p, search_end) if search_end > p else -1
            if lf < 0:
                return _need_more_or_too_large(end, max_end), None
            p = lf + 1

        if head_end > max_end:
            return HttpParseResult.error(431, "Request headers too large."), None

        # ---- Request line ----
        line_end, err = _get_line_end(buffer, head_start, first_lf, opt.allow_bare_lf)
        if err is not None:
            return HttpParseResult.error(400, err), None
        line_len = line_end - head_start
        if line_len > opt.max_request_line_length:
            return HttpParseResult.error(414, "Request line too long."), None

        sp1 = buffer.find(_SP, head_start, line_end)
        if sp1 <= head_start:
            return HttpParseResult.error(400, "Malformed request line."), None
        method_bytes = bytes(buffer[head_start:sp1])
        if not HttpChars.is_token_bytes(method_bytes):
            return HttpParseResult.error(400, "Invalid method."), None

        t_start = sp1 + 1
        sp2 = buffer.find(_SP, t_start, line_end)
        if sp2 < 0 or sp2 == t_start:
            return HttpParseResult.error(400, "Malformed request line."), None
        target_bytes = bytes(buffer[t_start:sp2])
        if not HttpChars.is_target_bytes(target_bytes):
            return HttpParseResult.error(400, "Invalid character in request target."), None

        ver_status, major, minor = _parse_version(buffer, sp2 + 1, line_end - sp2 - 1)
        if ver_status != 0:
            msg = "HTTP version not supported." if ver_status == 505 else "Malformed HTTP version."
            return HttpParseResult.error(ver_status, msg), None

        method = _KNOWN_METHODS.get(method_bytes)
        if method is None:
            method = method_bytes.decode("latin-1")
        target = target_bytes.decode("latin-1")
        if "#" in target:
            return HttpParseResult.error(400, "Fragment in request target."), None

        query: str | None = None
        authority: str | None = None
        if target[0] == "/":
            form = RequestTargetForm.ORIGIN
            path, query = _split_path_query(target)
        elif target == "*":
            if method != "OPTIONS":
                return HttpParseResult.error(400, "Asterisk target is only valid for OPTIONS."), None
            form = RequestTargetForm.ASTERISK
            path = "*"
        elif target[:7].lower() == "http://" or target[:8].lower() == "https://":
            scheme_end = target.index("://") + 3
            slash_idx = target.find("/", scheme_end)
            q_idx = target.find("?", scheme_end)
            if slash_idx >= 0 and q_idx >= 0:
                sep = min(slash_idx, q_idx)
            elif slash_idx >= 0:
                sep = slash_idx
            else:
                sep = q_idx
            authority = target[scheme_end:] if sep < 0 else target[scheme_end:sep]
            if not authority or "@" in authority:
                return HttpParseResult.error(400, "Invalid authority in request target."), None
            rest = "/" if sep < 0 else target[sep:]
            if rest[0] == "?":
                rest = "/" + rest
            path, query = _split_path_query(rest)
            form = RequestTargetForm.ABSOLUTE
        elif method == "CONNECT":
            return HttpParseResult.error(501, "CONNECT is not supported."), None
        else:
            return HttpParseResult.error(400, "Invalid request target."), None

        # ---- Header lines ----
        headers = HttpHeaders()
        line_start = first_lf + 1
        while True:
            lf = buffer.find(_LF, line_start, head_end)
            line_end, err = _get_line_end(buffer, line_start, lf, opt.allow_bare_lf)
            if err is not None:
                return HttpParseResult.error(400, err), None
            if line_end == line_start:
                break  # blank line: end of head

            first_byte = buffer[line_start]
            if first_byte == _SP or first_byte == _HTAB:
                return HttpParseResult.error(400, "Obsolete line folding is not allowed."), None

            colon = buffer.find(_COLON, line_start, line_end)
            if colon <= line_start:
                return HttpParseResult.error(400, "Malformed header line."), None
            name_bytes = bytes(buffer[line_start:colon])
            if not HttpChars.is_token_bytes(name_bytes):
                return HttpParseResult.error(400, "Invalid header name."), None

            vs = colon + 1
            ve = line_end
            while vs < ve and (buffer[vs] == _SP or buffer[vs] == _HTAB):
                vs += 1
            while ve > vs and (buffer[ve - 1] == _SP or buffer[ve - 1] == _HTAB):
                ve -= 1
            val_bytes = bytes(buffer[vs:ve])
            if val_bytes and not HttpChars.is_field_value_bytes(val_bytes):
                return HttpParseResult.error(400, "Invalid character in header value."), None

            if headers.count >= opt.max_header_count:
                return HttpParseResult.error(431, "Too many request headers."), None

            name = KnownHeaders.find(name_bytes)
            if name is None:
                name = name_bytes.decode("latin-1")
            headers.add(name, val_bytes.decode("latin-1"))
            line_start = lf + 1

        # ---- Semantics ----
        host_count = headers.count_of("Host")
        if host_count > 1:
            return HttpParseResult.error(400, "Multiple Host headers."), None
        if minor >= 1 and host_count == 0:
            return HttpParseResult.error(400, "Missing Host header."), None
        host = authority if authority is not None else (headers.get("Host") or "")
        if not HttpChars.is_valid_host(host):
            return HttpParseResult.error(400, "Invalid Host."), None

        kind = HttpBodyKind.NONE
        length = 0
        te = headers.get_all("Transfer-Encoding")
        has_cl = headers.contains("Content-Length")
        if te:
            if minor == 0:
                return HttpParseResult.error(400, "Transfer-Encoding is not allowed in HTTP/1.0 requests."), None
            if has_cl:
                return HttpParseResult.error(400, "Both Transfer-Encoding and Content-Length are present."), None
            codings = HttpRequestParser.split_list(te)
            if not codings:
                return HttpParseResult.error(400, "Empty Transfer-Encoding."), None
            if codings[-1].lower() != "chunked":
                return HttpParseResult.error(400, "The final transfer coding must be chunked."), None
            if len(codings) > 1:
                for c_item in codings[:-1]:
                    if c_item.lower() == "chunked":
                        return HttpParseResult.error(400, "chunked applied more than once."), None
                return HttpParseResult.error(501, "Unsupported transfer coding."), None
            kind = HttpBodyKind.CHUNKED
            length = -1
        elif has_cl:
            declared = -1
            for part in HttpRequestParser.split_list(headers.get_all("Content-Length")):
                v = _try_parse_digits(part)
                if v is None:
                    return HttpParseResult.error(400, "Invalid Content-Length."), None
                if declared >= 0 and v != declared:
                    return HttpParseResult.error(400, "Conflicting Content-Length values."), None
                declared = v
            if declared < 0:
                return HttpParseResult.error(400, "Invalid Content-Length."), None
            length = declared
            kind = HttpBodyKind.CONTENT_LENGTH if declared > 0 else HttpBodyKind.NONE

        close = False
        keep_alive_token = False
        for token in HttpRequestParser.split_list(headers.get_all("Connection")):
            tl = token.lower()
            if tl == "close":
                close = True
            elif tl == "keep-alive":
                keep_alive_token = True

        expect_continue = False
        expect = headers.get("Expect")
        if expect is not None:
            if expect.strip().lower() == "100-continue":
                expect_continue = minor >= 1
            else:
                return HttpParseResult.error(417, "Unsupported expectation."), None

        head = HttpRequestHead(
            method=method,
            target=target,
            target_form=form,
            path=path,
            query=query,
            version_major=major,
            version_minor=minor,
            headers=headers,
            host=host,
            body_kind=kind,
            content_length=length,
            keep_alive=(not close) if minor >= 1 else (keep_alive_token and not close),
            expect_continue=expect_continue,
        )
        return HttpParseResult.complete(head_end - offset), head

    @staticmethod
    def split_list(values: list[str]) -> list[str]:
        """Splits comma-separated list values, trimming whitespace and dropping empty elements."""
        result: list[str] = []
        for v in values:
            for part in v.split(","):
                t = part.strip(" \t")
                if t:
                    result.append(t)
        return result


def _need_more_or_too_large(end: int, max_end: int) -> HttpParseResult:
    if end > max_end:
        return HttpParseResult.error(431, "Request headers too large.")
    return NEED_MORE_DATA


def _get_line_end(
    buf: bytes | bytearray, line_start: int, lf: int, allow_bare_lf: bool
) -> tuple[int, str | None]:
    if lf > line_start and buf[lf - 1] == _CR:
        line_end = lf - 1
    else:
        line_end = lf
        if not allow_bare_lf:
            return line_end, "Bare LF line terminator."
    if line_end > line_start and buf.find(_CR, line_start, line_end) >= 0:
        return line_end, "Bare CR in request."
    return line_end, None


def _parse_version(buf: bytes | bytearray, start: int, length: int) -> tuple[int, int, int]:
    """Returns (status, major, minor): status 0 = ok, 400 = malformed, 505 = unsupported major."""
    if length != 8:
        return 400, 0, 0
    if buf[start : start + 5] != b"HTTP/":
        return 400, 0, 0
    ma = buf[start + 5]
    dot = buf[start + 6]
    mi = buf[start + 7]
    if ma < 48 or ma > 57 or dot != 46 or mi < 48 or mi > 57:
        return 400, 0, 0
    major = ma - 48
    if major != 1:
        return 505, major, 0
    minor = 0 if mi == 48 else 1  # HTTP/1.2+ is answered as 1.1 (RFC 9110 2.5)
    return 0, major, minor


def _split_path_query(target: str) -> tuple[str, str | None]:
    q = target.find("?")
    if q < 0:
        return target, None
    return target[:q], target[q + 1 :]


def _try_parse_digits(s: str) -> int | None:
    if not s or len(s) > 18:
        return None
    if not s.isascii() or not s.isdigit():
        return None
    return int(s)
