"""Unit tests for Tier 2 (pythonhttp.web) in memory without sockets."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from pythonhttp.core import HttpRequestParser
from pythonhttp.web import (
    HostingEnvironment,
    HttpCacheability,
    HttpContext,
    HttpCookie,
    HttpException,
    HttpRequest,
    HttpResponse,
    HttpResponseEndException,
    SameSiteMode,
    StaticFiles,
    html_encode,
    url_decode,
    url_encode,
)


class MemorySink:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.data.extend(data)

    def flush(self) -> None:
        pass

    @property
    def is_connected(self) -> bool:
        return True


class TestWebLayer(unittest.TestCase):
    def test_in_memory_request_and_response(self) -> None:
        raw = b"GET /echo?name=Adrian+CS&n=1&n=2 HTTP/1.1\r\nHost: localhost:8080\r\nCookie: theme=dark; a=b\r\n\r\n"
        _, head = HttpRequestParser.parse_head(raw)
        assert head is not None
        sink = MemorySink()
        req = HttpRequest(head)
        res = HttpResponse(sink, head)
        ctx = HttpContext(req, res)
        HttpContext.current = ctx
        try:
            self.assertEqual(req.path, "/echo")
            self.assertEqual(req.query_string["name"], "Adrian CS")
            self.assertEqual(req.query_string["n"], "1,2")
            self.assertEqual(req.cookies["theme"].value, "dark")  # type: ignore[union-attr]
            self.assertEqual(req.url.authority, "localhost:8080")
            res.set_cookie(HttpCookie("sid", "abc", http_only=True, same_site=SameSiteMode.LAX))
            res.content_type = "text/plain"
            res.write("Hello " + (req.query_string["name"] or ""))
            res.complete()
        finally:
            HttpContext.current = None

        wire = sink.data.decode("latin-1")
        self.assertIn("HTTP/1.1 200 OK\r\n", wire)
        self.assertIn("Content-Length: 15\r\n", wire)
        self.assertIn("Set-Cookie: sid=abc; path=/; HttpOnly; SameSite=Lax\r\n", wire)
        self.assertTrue(wire.endswith("\r\n\r\nHello Adrian CS"))

    def test_chunked_flush_and_end(self) -> None:
        _, head = HttpRequestParser.parse_head(b"GET /stream HTTP/1.1\r\nHost: h\r\n\r\n")
        assert head is not None
        sink = MemorySink()
        res = HttpResponse(sink, head)
        res.content_type = "text/plain"
        res.write("a")
        res.flush()
        res.write("bc")
        with self.assertRaises(HttpResponseEndException):
            res.end()
        res.write("ignored")
        wire = sink.data.decode("latin-1")
        self.assertIn("Transfer-Encoding: chunked\r\n", wire)
        self.assertTrue(wire.endswith("\r\n\r\n1\r\na\r\n2\r\nbc\r\n0\r\n\r\n"))

    def test_multipart_upload(self) -> None:
        boundary = "----testboundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="note"\r\n\r\n'
            "hello\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="a.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n"
            "ABC\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        raw = (
            f"POST /upload HTTP/1.1\r\nHost: h\r\n"
            f"Content-Type: multipart/form-data; boundary={boundary}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii")
        _, head = HttpRequestParser.parse_head(raw)
        assert head is not None
        req = HttpRequest(head, body, 0, len(body))
        self.assertEqual(req.form["note"], "hello")
        self.assertEqual(req.files.count, 1)
        f = req.files["file"]
        assert f is not None
        self.assertEqual(f.file_name, "a.txt")
        self.assertEqual(f.content_length, 3)
        self.assertEqual(f.to_bytes(), b"ABC")

    def test_map_path_and_safe_combine_traversal_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            HostingEnvironment.set_application_physical_path(tmp)
            self.assertTrue(HostingEnvironment.map_path("~/sub/a.txt").lower().startswith(tmp.lower()))
            for bad in ("/js/../app_data/x", "/../outside.txt", "C:\\Windows\\win.ini", "/a/b.", "/a/b "):
                with self.assertRaises(HttpException) as cm:
                    HostingEnvironment.map_path(bad)
                self.assertEqual(cm.exception.status_code, 400)
            self.assertIsNone(StaticFiles.safe_combine(tmp, "../secret.txt"))
            self.assertIsNone(StaticFiles.safe_combine(tmp, "a\\b.txt"))
            self.assertIsNone(StaticFiles.safe_combine(tmp, "a."))

    def test_encoding_helpers(self) -> None:
        self.assertEqual(html_encode("<a 'b' & \"c\">"), "&lt;a &#39;b&#39; &amp; &quot;c&quot;&gt;")
        self.assertEqual(url_encode("a b+c"), "a+b%2bc")
        self.assertEqual(url_decode("a+b%2bc"), "a b+c")

    def test_http_cache_policy_full_composition(self) -> None:
        _, head = HttpRequestParser.parse_head(b"GET /asset HTTP/1.1\r\nHost: h\r\n\r\n")
        assert head is not None
        sink = MemorySink()
        res = HttpResponse(sink, head)
        res.cache.set_cacheability(HttpCacheability.PUBLIC)
        res.cache.set_max_age(timedelta(minutes=5))
        res.cache.set_proxy_max_age(timedelta(hours=1))
        res.cache.set_revalidation()
        res.cache.set_no_transforms()
        res.cache.append_cache_extension("immutable")
        res.cache.set_etag('"v1"')
        dt = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
        res.cache.set_last_modified(dt)
        res.cache.set_expires(dt + timedelta(hours=1))
        res.write("ok")
        res.complete()

        wire = sink.data.decode("latin-1")
        self.assertIn(
            "Cache-Control: public, must-revalidate, max-age=300, s-maxage=3600, no-transform, immutable\r\n",
            wire,
        )
        self.assertIn('ETag: "v1"\r\n', wire)
        self.assertIn("Last-Modified: Fri, 25 Dec 2026 10:00:00 GMT\r\n", wire)
        self.assertIn("Expires: Fri, 25 Dec 2026 11:00:00 GMT\r\n", wire)

    def test_http_cache_policy_no_store_and_validation(self) -> None:
        _, head = HttpRequestParser.parse_head(b"GET /secret HTTP/1.1\r\nHost: h\r\n\r\n")
        assert head is not None
        sink = MemorySink()
        res = HttpResponse(sink, head)
        res.cache.set_cacheability(HttpCacheability.NO_CACHE)
        res.cache.set_no_store()
        with self.assertRaises(ValueError):
            res.cache.set_max_age(timedelta(seconds=-1))
        with self.assertRaises(ValueError):
            res.cache.append_cache_extension("bad\r\nInject: 1")
        res.write("secret")
        res.complete()

        wire = sink.data.decode("latin-1")
        self.assertIn("Cache-Control: no-cache, no-store\r\n", wire)


if __name__ == "__main__":
    unittest.main()
