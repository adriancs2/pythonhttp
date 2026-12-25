"""Asyncio Protocol connection with zero-thread idle/reading and ThreadPoolExecutor sync dispatch."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import threading
import time
from enum import Enum
from typing import TYPE_CHECKING

from ..core.chunked_decoder import ChunkedDecoder, ChunkedStatus
from ..core.http_headers import HttpHeaders
from ..core.http_request_head import HttpBodyKind, HttpParseStatus, HttpRequestHead
from ..core.http_request_parser import HttpRequestParser
from ..core.http_response_writer import HttpDate, HttpResponseWriter, HttpStatus
from ..web.common import HttpException, HttpResponseEndException, RequestConnectionInfo
from ..web.http_context import HttpContext
from ..web.http_request import HttpRequest
from ..web.http_response import HttpResponse
from ..web import http_utility

if TYPE_CHECKING:
    from .http_server import HttpServer
    from .server_options import ServerBinding


class _ConnState(Enum):
    IDLE = 0
    READING_HEAD = 1
    READING_BODY = 2
    DISPATCHING = 3
    CLOSING = 4


class _AsyncResponseSink:
    """
    Thread-safe IHttpResponseSink bridging synchronous worker threads to the asyncio Transport.
    Buffers writes locally until flush(), and respects transport backpressure via a threading.Event.
    """

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._buf = bytearray()

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if not data:
            return
        self._buf.extend(data)
        if len(self._buf) >= 64 * 1024:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        chunk = bytes(self._buf)
        self._buf.clear()
        self._conn._send_from_worker(chunk)

    @property
    def is_connected(self) -> bool:
        return not self._conn._closed


class Connection(asyncio.Protocol):
    """
    One client connection on the asyncio event loop:
      - Zero worker threads held while idle or while receiving slow headers/bodies.
      - Complete requests are dispatched to the server's ThreadPoolExecutor so synchronous
        handlers run straight through with HttpContext.current set.
    """

    def __init__(self, server: HttpServer, binding: ServerBinding, loop: asyncio.AbstractEventLoop) -> None:
        self._server = server
        self._o = server.options
        self._binding = binding
        self._loop = loop
        self._transport: asyncio.Transport | None = None
        self._remote_ip: str = "127.0.0.1"
        self._remote_port: int = 0
        self._local_ip: str = "127.0.0.1"
        self._local_port: int = binding.port

        self._state = _ConnState.IDLE
        self._buf = bytearray()
        self._head: HttpRequestHead | None = None
        self._chunked_decoder: ChunkedDecoder | None = None
        self._body_chunks: bytearray | None = None
        self._body_started: float = 0.0
        self._body_received: int = 0
        self._served: int = 0
        self._paused_reading: bool = False
        self._closed: bool = False
        self._removed: bool = False

        self._timer: asyncio.TimerHandle | None = None
        self._close_timer: asyncio.TimerHandle | None = None
        self._write_ready = threading.Event()
        self._write_ready.set()

    # ---------------- asyncio.Protocol callbacks (run on event loop thread) ----------------

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.Transport)
        self._transport = transport

        if self._server.is_stopping or not self._server._register_connection(self):
            self._closed = True
            transport.close()
            return

        sock = transport.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        peer = transport.get_extra_info("peername")
        if peer:
            self._remote_ip = peer[0]
            self._remote_port = peer[1]
        sockname = transport.get_extra_info("sockname")
        if sockname:
            self._local_ip = sockname[0]
            self._local_port = sockname[1]

        self._state = _ConnState.IDLE
        self._arm_timer(self._o.request_headers_timeout, self._on_head_timeout)

    def data_received(self, data: bytes) -> None:
        if self._closed or self._state == _ConnState.CLOSING:
            return
        if not data:
            return
        self._buf.extend(data)
        if self._state == _ConnState.DISPATCHING:
            if len(self._buf) > 64 * 1024 and not self._paused_reading and self._transport is not None:
                self._paused_reading = True
                self._transport.pause_reading()
            return
        self._process_buffer()

    def eof_received(self) -> bool:
        if self._state == _ConnState.CLOSING:
            self._close_now()
            return False
        if self._state == _ConnState.DISPATCHING:
            # Client half-closed after sending request; let the handler finish sending response.
            return True
        self._close_now()
        return False

    def pause_writing(self) -> None:
        self._write_ready.clear()

    def resume_writing(self) -> None:
        self._write_ready.set()

    def connection_lost(self, exc: Exception | None) -> None:
        self._closed = True
        self._write_ready.set()
        self._cancel_timer()
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None
        if not self._removed:
            self._removed = True
            self._server._unregister_connection(self)

    # ---------------- Request framing on the event loop ----------------

    def _process_buffer(self) -> None:
        while not self._closed and self._state not in (_ConnState.DISPATCHING, _ConnState.CLOSING):
            if self._state == _ConnState.IDLE:
                if not self._buf:
                    return
                self._state = _ConnState.READING_HEAD
                self._arm_timer(self._o.request_headers_timeout, self._on_head_timeout)

            if self._state == _ConnState.READING_HEAD:
                res, head = HttpRequestParser.parse_head(self._buf, 0, len(self._buf), self._o.parser)
                if res.status == HttpParseStatus.NEED_MORE_DATA:
                    if len(self._buf) > self._o.parser.max_header_bytes + 4096:
                        self._send_error_and_close(431, "Request headers too large.")
                    return
                if res.status == HttpParseStatus.ERROR:
                    self._send_error_and_close(res.error_status_code, res.error_message)
                    return

                assert head is not None
                del self._buf[: res.consumed]
                self._head = head

                if head.body_kind == HttpBodyKind.NONE:
                    self._dispatch(head, b"")
                    return

                if head.body_kind == HttpBodyKind.CONTENT_LENGTH:
                    if head.content_length > self._o.max_request_body_size:
                        self._send_error_and_close(413, "Request body too large.")
                        return
                    if len(self._buf) >= head.content_length:
                        body = bytes(self._buf[: head.content_length])
                        del self._buf[: head.content_length]
                        self._dispatch(head, body)
                        return
                    if head.expect_continue:
                        self._transport_write(HttpResponseWriter.CONTINUE_100)
                    self._state = _ConnState.READING_BODY
                    self._body_started = time.monotonic()
                    self._body_received = len(self._buf)
                    self._arm_timer(self._o.body_read_timeout, self._on_body_timeout)
                    return

                # Chunked body
                if head.expect_continue:
                    self._transport_write(HttpResponseWriter.CONTINUE_100)
                self._chunked_decoder = ChunkedDecoder(allow_bare_lf=self._o.parser.allow_bare_lf)
                self._body_chunks = bytearray()
                self._body_started = time.monotonic()
                self._body_received = 0
                self._state = _ConnState.READING_BODY
                self._arm_timer(self._o.body_read_timeout, self._on_body_timeout)
                # Fall through to READING_BODY immediately to consume buffered bytes

            if self._state == _ConnState.READING_BODY:
                head = self._head
                assert head is not None
                if head.body_kind == HttpBodyKind.CONTENT_LENGTH:
                    self._body_received = len(self._buf)
                    if len(self._buf) >= head.content_length:
                        body = bytes(self._buf[: head.content_length])
                        del self._buf[: head.content_length]
                        self._dispatch(head, body)
                        return
                    if not self._rate_ok():
                        self._send_error_and_close(408, "Request body is arriving too slowly.")
                        return
                    self._arm_timer(self._o.body_read_timeout, self._on_body_timeout)
                    return

                # Chunked decoding
                decoder = self._chunked_decoder
                chunks = self._body_chunks
                assert decoder is not None and chunks is not None
                while self._buf:
                    st, consumed, d_off, d_cnt = decoder.decode(self._buf, 0, len(self._buf))
                    if st == ChunkedStatus.DATA:
                        if len(chunks) + d_cnt > self._o.max_request_body_size:
                            self._send_error_and_close(413, "Request body too large.")
                            return
                        chunks.extend(self._buf[d_off : d_off + d_cnt])
                        del self._buf[:consumed]
                        self._body_received += consumed
                        continue
                    del self._buf[:consumed]
                    self._body_received += consumed
                    if st == ChunkedStatus.COMPLETE:
                        body = bytes(chunks)
                        self._chunked_decoder = None
                        self._body_chunks = None
                        self._dispatch(head, body)
                        return
                    if st == ChunkedStatus.ERROR:
                        self._send_error_and_close(400, f"Invalid chunked body: {decoder.error_message}")
                        return
                    # NEED_MORE_DATA
                    break

                if not self._rate_ok():
                    self._send_error_and_close(408, "Request body is arriving too slowly.")
                    return
                self._arm_timer(self._o.body_read_timeout, self._on_body_timeout)
                return

    def _rate_ok(self) -> bool:
        min_rate = self._o.min_request_body_bytes_per_second
        if min_rate <= 0:
            return True
        elapsed = time.monotonic() - self._body_started
        if elapsed <= self._o.min_data_rate_grace_period:
            return True
        return (self._body_received / elapsed) >= min_rate

    # ---------------- Worker dispatch ----------------

    def _dispatch(self, head: HttpRequestHead, body: bytes) -> None:
        self._cancel_timer()
        self._state = _ConnState.DISPATCHING
        self._server._enter_active_request()
        self._server._count_request()
        try:
            self._server._executor.submit(self._run_handler, head, body)
        except RuntimeError:
            # Executor already shut down
            self._server._leave_active_request()
            self._close_now()

    def _run_handler(self, head: HttpRequestHead, body: bytes) -> None:
        keep = False
        try:
            info = RequestConnectionInfo(
                remote_address=self._remote_ip,
                remote_port=self._remote_port,
                local_address=self._local_ip,
                local_port=self._local_port,
                is_secure=self._binding.is_https,
                peer_address=self._remote_ip,
            )
            self._apply_forwarded_headers(head, info)

            sink = _AsyncResponseSink(self)
            request = HttpRequest(head, body, 0, len(body), info, self._o.request)
            response = HttpResponse(sink, head)
            response.server_header = self._o.server_header
            context = HttpContext(request, response)

            HttpContext.current = context
            try:
                self._server._handler(context)
            except HttpResponseEndException:
                pass
            except Exception as ex:
                if self._closed:
                    return
                if not self._handle_error(context, ex):
                    return
            finally:
                HttpContext.current = None

            try:
                keep = response.complete()
            except Exception as ex:
                if self._closed:
                    return
                if not self._handle_error(context, ex):
                    return
                try:
                    keep = response.complete()
                except Exception:
                    return

            keep = keep and head.keep_alive and not self._server.is_stopping
        except Exception as ex:
            if not self._closed:
                self._server._log_message(f"Connection error: {ex}")
            keep = False
        finally:
            self._server._leave_active_request()
            if not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._on_handler_complete, keep)

    def _handle_error(self, context: HttpContext, ex: Exception) -> bool:
        status = 500
        if isinstance(ex, HttpException) and 400 <= ex.status_code < 600:
            status = ex.status_code
        if status >= 500:
            self._server._report_error(context, ex)
        r = context.response
        if r.headers_written:
            return False
        try:
            r.reset()
            r.status_code = status
            r.content_type = "text/html"
            r.cache_control = "no-store"
            title = f"{status} {HttpStatus.get_reason_phrase(status)}"
            if self._o.detailed_errors:
                import traceback

                detail = f"<pre>{http_utility.html_encode(traceback.format_exc())}</pre>"
            elif isinstance(ex, HttpException) and status < 500:
                detail = f"<p>{http_utility.html_encode(ex.message)}</p>"
            else:
                detail = ""
            r.write(
                f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                f"<body><h1>{title}</h1>{detail}</body></html>"
            )
            return True
        except Exception:
            return False

    def _on_handler_complete(self, keep_alive: bool) -> None:
        if self._closed:
            return
        self._served += 1
        max_reqs = self._o.max_requests_per_connection
        if not keep_alive or self._server.is_stopping or (max_reqs > 0 and self._served >= max_reqs):
            self._graceful_close()
            return

        if self._paused_reading and self._transport is not None:
            self._paused_reading = False
            self._transport.resume_reading()

        self._head = None
        self._state = _ConnState.IDLE
        if self._buf:
            self._process_buffer()
        else:
            self._arm_timer(self._o.keep_alive_timeout, self._on_idle_timeout)

    # ---------------- Writing from worker thread ----------------

    def _send_from_worker(self, chunk: bytes) -> None:
        if self._closed:
            raise ConnectionResetError("Client disconnected.")
        if not self._write_ready.wait(timeout=self._o.send_timeout):
            if not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._abort_now)
            raise TimeoutError("Timed out sending response.")
        if self._closed:
            raise ConnectionResetError("Client disconnected.")
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._transport_write, chunk)

    def _transport_write(self, data: bytes) -> None:
        if self._closed or self._transport is None:
            return
        try:
            self._transport.write(data)
        except Exception:
            self._abort_now()

    # ---------------- Forwarded headers ----------------

    def _apply_forwarded_headers(self, head: HttpRequestHead, info: RequestConnectionInfo) -> None:
        if not self._o.trusted_proxies or not self._is_trusted(info.peer_address):
            return
        xff = head.headers.get_combined("X-Forwarded-For")
        if xff is not None:
            parts = xff.split(",")
            for part in reversed(parts):
                s = part.strip()
                try:
                    ip = ipaddress.ip_address(s)
                except ValueError:
                    break
                norm = RequestConnectionInfo.normalize(ip)
                if norm is None:
                    break
                info.remote_address = norm
                if not self._is_trusted(norm):
                    break
        proto = head.headers.get_combined("X-Forwarded-Proto")
        if proto is not None:
            last = proto.split(",")[-1].strip().lower()
            if last == "https":
                info.is_secure = True
            elif last == "http":
                info.is_secure = False

    def _is_trusted(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
        if ip is None:
            return False
        for p in self._o.trusted_proxies:
            if RequestConnectionInfo.normalize(p) == ip:
                return True
        return False

    # ---------------- Timeouts, errors, closing ----------------

    def _arm_timer(self, seconds: float, callback) -> None:
        self._cancel_timer()
        if seconds > 0 and not self._closed:
            self._timer = self._loop.call_later(seconds, callback)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _on_idle_timeout(self) -> None:
        if self._state == _ConnState.IDLE:
            self._close_now()

    def _on_head_timeout(self) -> None:
        if self._state == _ConnState.READING_HEAD and self._buf:
            self._send_error_and_close(408, "Timed out receiving request headers.")
        elif self._state in (_ConnState.IDLE, _ConnState.READING_HEAD):
            self._close_now()

    def _on_body_timeout(self) -> None:
        if self._state == _ConnState.READING_BODY:
            self._send_error_and_close(408, "Timed out receiving the request body.")

    def _send_error_and_close(self, status: int, message: str | None) -> None:
        if self._closed or self._state == _ConnState.CLOSING:
            return
        self._cancel_timer()
        self._state = _ConnState.CLOSING
        try:
            suffix = f": {message}" if message else ""
            body = f"{status} {HttpStatus.get_reason_phrase(status)}{suffix}\r\n".encode("utf-8")
            h = HttpHeaders()
            h.add("Date", HttpDate.format())
            if self._o.server_header:
                h.add("Server", self._o.server_header)
            h.add("Content-Type", "text/plain; charset=utf-8")
            h.add("Content-Length", str(len(body)))
            h.add("Connection", "close")
            head = HttpResponseWriter.build_head(status, None, h)
            self._transport_write(head + body)
        except Exception:
            pass
        self._graceful_close()

    def _graceful_close(self) -> None:
        self._cancel_timer()
        self._state = _ConnState.CLOSING
        if self._transport is None:
            return
        if self._paused_reading:
            self._paused_reading = False
            try:
                self._transport.resume_reading()
            except Exception:
                pass
        try:
            if self._transport.can_write_eof():
                self._transport.write_eof()
        except Exception:
            pass
        # Give client a brief window to read final response bytes and close cleanly without RST.
        if self._close_timer is None:
            self._close_timer = self._loop.call_later(0.15, self._close_now)

    def _close_now(self) -> None:
        self._cancel_timer()
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None
        self._closed = True
        self._write_ready.set()
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass

    def _abort_now(self) -> None:
        self._cancel_timer()
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None
        self._closed = True
        self._write_ready.set()
        if self._transport is not None:
            try:
                self._transport.abort()
            except Exception:
                pass

    def close_if_idle(self) -> None:
        if self._state == _ConnState.IDLE:
            self._close_now()
