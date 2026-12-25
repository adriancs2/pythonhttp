"""Integration tests for Tier 3 (HttpServer) over real loopback TCP sockets."""

from __future__ import annotations

import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from pythonhttp import HostingEnvironment, HttpServer, Request, Response, ServerOptions, StaticFiles, WebApp
from self_signed import generate_self_signed_pem


def raw_exchange(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


class TestHttpServer(unittest.TestCase):
    def test_basic_keepalive_and_static(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            static_dir = os.path.join(tmp, "public", "static")
            os.makedirs(static_dir, exist_ok=True)
            with open(os.path.join(static_dir, "hello.txt"), "wb") as f:
                f.write(b"0123456789")

            opts = ServerOptions()
            opts.content_root = tmp
            opts.listen_http(0, "127.0.0.1")

            def handler(_ctx) -> None:
                if StaticFiles.try_serve("/static/", "public/static"):
                    return
                if Request.path == "/ping":
                    Response.content_type = "text/plain"
                    Response.write("pong")
                    return
                if Request.path == "/stream":
                    Response.content_type = "text/plain"
                    for p in ("a", "b", "c"):
                        Response.write(p)
                        Response.flush()
                    return
                Response.status_code = 404
                Response.write("not found")

            with HttpServer(opts) as srv:
                srv.start(handler)
                port = srv.local_endpoints[0][1]

                # 1. Pipelined keep-alive requests on one socket
                resp = raw_exchange(
                    port,
                    b"GET /ping HTTP/1.1\r\nHost: localhost\r\n\r\n"
                    b"GET /ping HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
                )
                self.assertEqual(resp.count(b"HTTP/1.1 200 OK"), 2)
                self.assertEqual(resp.count(b"\r\n\r\npong"), 2)

                # 2. Range request on static file
                resp = raw_exchange(
                    port,
                    b"GET /static/hello.txt HTTP/1.1\r\nHost: localhost\r\nRange: bytes=2-5\r\nConnection: close\r\n\r\n",
                )
                self.assertIn(b"HTTP/1.1 206 Partial Content\r\n", resp)
                self.assertIn(b"Content-Range: bytes 2-5/10\r\n", resp)
                self.assertTrue(resp.endswith(b"\r\n\r\n2345"))

                # 3. Streaming chunked response
                resp = raw_exchange(
                    port,
                    b"GET /stream HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
                )
                self.assertIn(b"Transfer-Encoding: chunked\r\n", resp)
                self.assertTrue(resp.endswith(b"\r\n\r\n1\r\na\r\n1\r\nb\r\n1\r\nc\r\n0\r\n\r\n"))

    def test_trusted_proxies_and_forwarded_headers(self) -> None:
        # 1. Without TrustedProxies: forwarded headers are ignored
        opts_untrusted = ServerOptions()
        opts_untrusted.listen_http(0, "127.0.0.1")

        def handler(_ctx) -> None:
            Response.content_type = "text/plain"
            Response.write(f"{Request.user_host_address}|{Request.is_secure_connection}|{Request.is_local}|{Request.url.scheme}")

        with HttpServer(opts_untrusted) as srv:
            srv.start(handler)
            port = srv.local_endpoints[0][1]
            resp = raw_exchange(
                port,
                b"GET /info HTTP/1.1\r\nHost: example.com\r\n"
                b"X-Forwarded-For: 203.0.113.5\r\nX-Forwarded-Proto: https\r\nConnection: close\r\n\r\n",
            )
            self.assertTrue(resp.endswith(b"\r\n\r\n127.0.0.1|False|True|http"))

        # 2. With TrustedProxies (127.0.0.1 and 10.0.0.1): resolves rightmost untrusted IP and proto
        opts_trusted = ServerOptions()
        opts_trusted.listen_http(0, "127.0.0.1")
        opts_trusted.add_trusted_proxy("127.0.0.1")
        opts_trusted.add_trusted_proxy("10.0.0.1")

        with HttpServer(opts_trusted) as srv:
            srv.start(handler)
            port = srv.local_endpoints[0][1]

            # Single hop
            resp = raw_exchange(
                port,
                b"GET /info HTTP/1.1\r\nHost: example.com\r\n"
                b"X-Forwarded-For: 203.0.113.5\r\nX-Forwarded-Proto: https\r\nConnection: close\r\n\r\n",
            )
            self.assertTrue(resp.endswith(b"\r\n\r\n203.0.113.5|True|False|https"))

            # Multi-hop: skips trusted 10.0.0.1, stops at untrusted 203.0.113.9 (ignores spoofed 198.51.100.1)
            resp = raw_exchange(
                port,
                b"GET /info HTTP/1.1\r\nHost: example.com\r\n"
                b"X-Forwarded-For: 198.51.100.1, 203.0.113.9, 10.0.0.1\r\n"
                b"X-Forwarded-Proto: http, https\r\nConnection: close\r\n\r\n",
            )
            self.assertTrue(resp.endswith(b"\r\n\r\n203.0.113.9|True|False|https"))

    def test_background_work_graceful_shutdown_and_errors(self) -> None:
        started = threading.Event()
        saw_cancel = threading.Event()
        finished = threading.Event()
        errors: list[Exception] = []
        HostingEnvironment.background_work_error = errors.append

        opts = ServerOptions()
        opts.shutdown_timeout = 5.0
        opts.listen_http(0, "127.0.0.1")

        def handler(_ctx) -> None:
            def _job(token: threading.Event) -> None:
                started.set()
                if token.wait(timeout=3.0):
                    saw_cancel.set()
                time.sleep(0.05)
                finished.set()

            WebApp.background_work(_job)
            WebApp.background_work(lambda _tok: (_ for _ in ()).throw(RuntimeError("bg-boom")))
            Response.write("queued")

        try:
            srv = HttpServer(opts)
            srv.start(handler)
            port = srv.local_endpoints[0][1]
            resp = raw_exchange(port, b"GET /start HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            self.assertTrue(resp.endswith(b"\r\n\r\nqueued"))
            self.assertTrue(started.wait(timeout=2.0))

            # stop() must signal shutdown_token and wait until _job finishes
            srv.stop()
            self.assertTrue(saw_cancel.is_set())
            self.assertTrue(finished.is_set())
            self.assertEqual(HostingEnvironment.pending_background_work_items(), 0)
            self.assertEqual(len(errors), 1)
            self.assertEqual(str(errors[0]), "bg-boom")

            # New work queued after shutdown is ignored
            ran_after = threading.Event()
            WebApp.background_work(lambda _tok: ran_after.set())
            time.sleep(0.05)
            self.assertFalse(ran_after.is_set())
        finally:
            HostingEnvironment.background_work_error = None
            HostingEnvironment.begin_hosting()

    def test_tls_and_certificate_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert_path = os.path.join(tmp, "server.crt")
            key_path = os.path.join(tmp, "server.key")

            cert1, key1 = generate_self_signed_pem("cert-one.test")
            with open(cert_path, "w", encoding="ascii") as f:
                f.write(cert1)
            with open(key_path, "w", encoding="ascii") as f:
                f.write(key1)

            logs: list[str] = []
            opts = ServerOptions()
            opts.content_root = tmp
            opts.tls_reload_interval = 0.1
            opts.log = logs.append
            opts.listen_https(0, cert_file=cert_path, key_file=key_path, address="127.0.0.1")

            def handler(_ctx) -> None:
                Response.content_type = "text/plain"
                Response.write(f"secure={Request.is_secure_connection}")

            def tls_request_and_cn(port: int) -> tuple[bytes, str]:
                client_ctx = ssl.create_default_context()
                client_ctx.check_hostname = False
                client_ctx.verify_mode = ssl.CERT_NONE
                with socket.create_connection(("127.0.0.1", port), timeout=5.0) as raw_sock:
                    with client_ctx.wrap_socket(raw_sock, server_hostname="localhost") as tls_sock:
                        der_cert = tls_sock.getpeercert(binary_form=True)
                        assert der_cert is not None
                        tls_sock.sendall(b"GET /tls HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                        chunks: list[bytes] = []
                        while True:
                            d = tls_sock.recv(4096)
                            if not d:
                                break
                            chunks.append(d)
                        # Extract CN text directly from DER bytes (UTF8String inside subject)
                        cn = "cert-two.test" if b"cert-two.test" in der_cert else (
                            "cert-one.test" if b"cert-one.test" in der_cert else "unknown"
                        )
                        return b"".join(chunks), cn

            with HttpServer(opts) as srv:
                srv.start(handler)
                port = srv.local_endpoints[0][1]

                # 1. Initial cert is served over HTTPS
                resp1, cn1 = tls_request_and_cn(port)
                self.assertTrue(resp1.endswith(b"\r\n\r\nsecure=True"))
                self.assertEqual(cn1, "cert-one.test")

                # 2. Replace PEM files with cert-two.test and wait for reload timer
                cert2, key2 = generate_self_signed_pem("cert-two.test")
                with open(cert_path, "w", encoding="ascii") as f:
                    f.write(cert2)
                with open(key_path, "w", encoding="ascii") as f:
                    f.write(key2)

                deadline = time.monotonic() + 3.0
                cn2 = cn1
                while time.monotonic() < deadline:
                    resp2, cn2 = tls_request_and_cn(port)
                    if cn2 == "cert-two.test":
                        self.assertTrue(resp2.endswith(b"\r\n\r\nsecure=True"))
                        break
                    time.sleep(0.05)
                self.assertEqual(cn2, "cert-two.test")

                # 3. Corrupt cert file: server logs error once and keeps serving cert-two.test
                with open(cert_path, "w", encoding="ascii") as f:
                    f.write("not a valid pem")
                time.sleep(0.25)
                resp3, cn3 = tls_request_and_cn(port)
                self.assertTrue(resp3.endswith(b"\r\n\r\nsecure=True"))
                self.assertEqual(cn3, "cert-two.test")
                self.assertTrue(any("Could not reload the TLS certificate" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
