"""Unit tests for Tier 1 (pythonhttp.core)."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from pythonhttp.core import (
    ChunkedDecoder,
    ChunkedStatus,
    HttpBodyKind,
    HttpChars,
    HttpDate,
    HttpHeaders,
    HttpParseStatus,
    HttpRequestParser,
    HttpResponseWriter,
    HttpStatus,
    ParserOptions,
    RequestTargetForm,
)


class TestHttpRequestParser(unittest.TestCase):
    def test_basic_get(self) -> None:
        raw = b"GET /hello?a=1&b=2 HTTP/1.1\r\nHost: example.com\r\nUser-Agent: test\r\n\r\n"
        res, head = HttpRequestParser.parse_head(raw)
        self.assertEqual(res.status, HttpParseStatus.COMPLETE)
        self.assertEqual(res.consumed, len(raw))
        assert head is not None
        self.assertEqual(head.method, "GET")
        self.assertEqual(head.target, "/hello?a=1&b=2")
        self.assertEqual(head.target_form, RequestTargetForm.ORIGIN)
        self.assertEqual(head.path, "/hello")
        self.assertEqual(head.query, "a=1&b=2")
        self.assertEqual(head.version, "HTTP/1.1")
        self.assertEqual(head.host, "example.com")
        self.assertTrue(head.keep_alive)
        self.assertEqual(head.body_kind, HttpBodyKind.NONE)
        self.assertEqual(head.content_length, 0)

    def test_resumable_partial_reads(self) -> None:
        raw = b"POST /upload HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\n\r\nhello"
        for i in range(1, raw.index(b"\r\n\r\n") + 4):
            res, head = HttpRequestParser.parse_head(raw[:i])
            self.assertEqual(res.status, HttpParseStatus.NEED_MORE_DATA, f"failed at i={i}")
            self.assertIsNone(head)
        res, head = HttpRequestParser.parse_head(raw)
        self.assertEqual(res.status, HttpParseStatus.COMPLETE)
        assert head is not None
        self.assertEqual(head.body_kind, HttpBodyKind.CONTENT_LENGTH)
        self.assertEqual(head.content_length, 5)
        self.assertEqual(raw[res.consumed :], b"hello")

    def test_smuggling_te_and_cl_rejected(self) -> None:
        raw = b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\n"
        res, _ = HttpRequestParser.parse_head(raw)
        self.assertEqual(res.status, HttpParseStatus.ERROR)
        self.assertEqual(res.error_status_code, 400)

    def test_conflicting_content_length_rejected(self) -> None:
        raw = b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\n"
        res, _ = HttpRequestParser.parse_head(raw)
        self.assertEqual(res.status, HttpParseStatus.ERROR)
        self.assertEqual(res.error_status_code, 400)

    def test_identical_duplicate_content_length_accepted(self) -> None:
        raw = b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 5, 5\r\n\r\n"
        res, head = HttpRequestParser.parse_head(raw)
        self.assertEqual(res.status, HttpParseStatus.COMPLETE)
        assert head is not None
        self.assertEqual(head.content_length, 5)

    def test_obs_fold_and_space_before_colon_rejected(self) -> None:
        for raw in (
            b"GET / HTTP/1.1\r\nHost: h\r\nX-A: 1\r\n folded\r\n\r\n",
            b"GET / HTTP/1.1\r\nHost: h\r\nX-A : 1\r\n\r\n",
            b"GET / HTTP/1.1\nHost: h\n\n",
            b"GET / HTTP/1.1\r\nHost: h\r\nX-A: a\rb\r\n\r\n",
        ):
            res, _ = HttpRequestParser.parse_head(raw)
            self.assertEqual(res.status, HttpParseStatus.ERROR)
            self.assertEqual(res.error_status_code, 400)

    def test_limits_414_and_431(self) -> None:
        opt = ParserOptions(max_request_line_length=20, max_header_bytes=64, max_header_count=2)
        res, _ = HttpRequestParser.parse_head(b"GET /" + b"a" * 30 + b" HTTP/1.1\r\nHost: h\r\n\r\n", options=opt)
        self.assertEqual(res.status, HttpParseStatus.ERROR)
        self.assertEqual(res.error_status_code, 414)

        res, _ = HttpRequestParser.parse_head(b"GET / HTTP/1.1\r\nHost: h\r\nA: 1\r\nB: 2\r\n\r\n", options=opt)
        self.assertEqual(res.status, HttpParseStatus.ERROR)
        self.assertEqual(res.error_status_code, 431)

    def test_http_version_12_and_20(self) -> None:
        res, head = HttpRequestParser.parse_head(b"GET / HTTP/1.2\r\nHost: h\r\n\r\n")
        self.assertEqual(res.status, HttpParseStatus.COMPLETE)
        assert head is not None
        self.assertEqual(head.version, "HTTP/1.1")

        res, _ = HttpRequestParser.parse_head(b"GET / HTTP/2.0\r\nHost: h\r\n\r\n")
        self.assertEqual(res.status, HttpParseStatus.ERROR)
        self.assertEqual(res.error_status_code, 505)


class TestChunkedDecoder(unittest.TestCase):
    def test_incremental_byte_by_byte(self) -> None:
        wire = b"5;ext=1\r\nHello\r\n6\r\n World\r\n0\r\nX-Trailer: ok\r\n\r\nNEXT"
        dec = ChunkedDecoder()
        out = bytearray()
        pos = 0
        while pos < len(wire):
            st, consumed, d_off, d_cnt = dec.decode(wire, pos, 1)
            pos += consumed
            if st == ChunkedStatus.DATA:
                out.extend(wire[d_off : d_off + d_cnt])
            elif st == ChunkedStatus.COMPLETE:
                break
            elif st == ChunkedStatus.ERROR:
                self.fail(f"Unexpected error: {dec.error_message}")
        self.assertTrue(dec.is_complete)
        self.assertEqual(bytes(out), b"Hello World")
        self.assertEqual(wire[pos:], b"NEXT")


class TestResponseWriterAndDate(unittest.TestCase):
    def test_header_injection_rejected(self) -> None:
        h = HttpHeaders()
        h.add("X-Bad", "ok\r\nSet-Cookie: evil=1")
        with self.assertRaises(ValueError):
            HttpResponseWriter.build_head(200, None, h)

    def test_date_roundtrip(self) -> None:
        dt = datetime(2026, 12, 25, 8, 30, 0, tzinfo=timezone.utc)
        s = HttpDate.format(dt)
        self.assertEqual(s, "Fri, 25 Dec 2026 08:30:00 GMT")
        parsed = HttpDate.try_parse(s)
        self.assertEqual(parsed, dt)
        self.assertTrue(HttpStatus.forbids_body(204))
        self.assertTrue(HttpStatus.forbids_body(304))
        self.assertFalse(HttpStatus.forbids_body(200))
        self.assertTrue(HttpChars.is_token("Content-Type"))
        self.assertFalse(HttpChars.is_token("Bad Header"))


if __name__ == "__main__":
    unittest.main()
