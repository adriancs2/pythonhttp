"""High-concurrency, zero-dependency HTTP/1.1 server built on asyncio + ThreadPoolExecutor."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from ..web.hosting import HostingEnvironment
from ..web.http_context import HttpContext
from .connection import Connection
from .server_options import ServerBinding, ServerOptions


class HttpServer:
    """
    Dependency-free HTTP/1.1 server:
      1. Zero worker threads held while connections wait for requests or sit idle in keep-alive
         (asyncio ProactorEventLoop/IOCP on Windows, epoll/kqueue on Unix).
      2. Synchronous handler execution on ThreadPoolExecutor with HttpContext.current set.
    """

    def __init__(self, options: ServerOptions) -> None:
        if options is None:
            raise ValueError("options is required")
        self._o = options
        self._handler: Callable[[HttpContext], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._local_endpoints: list[tuple[str, int]] = []
        self._executor: ThreadPoolExecutor | None = None

        self._lock = threading.Lock()
        self._connections: set[Connection] = set()
        self._started = False
        self._stopping = False
        self._stop_called = False
        self._stopped = threading.Event()
        self._active_connections = 0
        self._active_requests = 0
        self._total_connections = 0
        self._total_requests = 0

        self._tls_timer: threading.Timer | None = None
        self._last_tls_error: str | None = None

    @property
    def options(self) -> ServerOptions:
        return self._o

    @property
    def local_endpoints(self) -> list[tuple[str, int]]:
        return list(self._local_endpoints)

    @property
    def active_connections(self) -> int:
        with self._lock:
            return self._active_connections

    @property
    def active_requests(self) -> int:
        with self._lock:
            return self._active_requests

    @property
    def total_connections(self) -> int:
        with self._lock:
            return self._total_connections

    @property
    def total_requests(self) -> int:
        with self._lock:
            return self._total_requests

    @property
    def is_stopping(self) -> bool:
        return self._stopping

    def start(self, handler: Callable[[HttpContext], None]) -> None:
        """Binds all endpoints and starts accepting connections. Returns immediately."""
        if handler is None:
            raise ValueError("handler is required")
        with self._lock:
            if self._started:
                raise RuntimeError("The server was already started.")
            if not self._o.bindings:
                raise RuntimeError("No bindings configured. Call listen_http or listen_https.")
            self._started = True
        self._handler = handler

        HostingEnvironment.begin_hosting(self._o.content_root)
        self._executor = ThreadPoolExecutor(max_workers=self._o.max_workers, thread_name_prefix="pythonhttp-worker")

        ready = threading.Event()
        start_error: list[BaseException] = []

        def _loop_main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(self._bind_all(loop))
            except BaseException as ex:
                start_error.append(ex)
                ready.set()
                loop.close()
                return
            ready.set()
            try:
                loop.run_forever()
            finally:
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                except Exception:
                    pass
                loop.close()

        self._loop_thread = threading.Thread(target=_loop_main, daemon=True, name="pythonhttp-io")
        self._loop_thread.start()
        ready.wait()

        if start_error:
            self._executor.shutdown(wait=False)
            raise start_error[0]

        if self._o.tls_reload_interval > 0 and any(b.cert_file is not None for b in self._o.bindings):
            self._schedule_tls_reload()

    async def _bind_all(self, loop: asyncio.AbstractEventLoop) -> None:
        servers: list[asyncio.AbstractServer] = []
        endpoints: list[tuple[str, int]] = []
        try:
            for binding in self._o.bindings:
                kwargs: dict = {
                    "backlog": 512,
                }
                if binding.is_https:
                    kwargs["ssl"] = binding.ssl_context
                    kwargs["ssl_handshake_timeout"] = self._o.tls_handshake_timeout

                def _factory(b: ServerBinding = binding) -> Connection:
                    return Connection(self, b, loop)

                srv = await loop.create_server(_factory, host=binding.address, port=binding.port, **kwargs)
                servers.append(srv)
                if srv.sockets:
                    sn = srv.sockets[0].getsockname()
                    endpoints.append((sn[0], sn[1]))
                else:
                    endpoints.append((binding.address, binding.port))
        except BaseException:
            for srv in servers:
                srv.close()
            raise
        self._servers = servers
        self._local_endpoints = endpoints

    def run(self, handler: Callable[[HttpContext], None], on_started: Callable[[], None] | None = None) -> None:
        """Starts the server and blocks until Ctrl+C or stop()."""
        self.start(handler)
        if on_started is not None:
            on_started()
        try:
            while not self._stopped.wait(0.2):
                pass
        except KeyboardInterrupt:
            self.stop()

    def wait_for_shutdown(self) -> None:
        self._stopped.wait()

    def stop(self) -> None:
        """Graceful stop: stops accepting, closes idle connections, waits for active requests and background work."""
        with self._lock:
            if self._stop_called:
                already = True
            else:
                self._stop_called = True
                self._stopping = True
                already = False
        if already:
            self._stopped.wait()
            return

        if self._tls_timer is not None:
            self._tls_timer.cancel()
            self._tls_timer = None

        loop = self._loop
        if loop is not None and not loop.is_closed():
            def _close_listeners() -> None:
                for srv in self._servers:
                    srv.close()
                for c in list(self._connections):
                    c.close_if_idle()

            loop.call_soon_threadsafe(_close_listeners)

        deadline = time.monotonic() + self._o.shutdown_timeout
        while True:
            if loop is not None and not loop.is_closed():
                def _close_idle() -> None:
                    for c in list(self._connections):
                        c.close_if_idle()

                loop.call_soon_threadsafe(_close_idle)
            if self.active_connections == 0:
                break
            if time.monotonic() >= deadline:
                if loop is not None and not loop.is_closed():
                    def _abort_all() -> None:
                        for c in list(self._connections):
                            c._abort_now()

                    loop.call_soon_threadsafe(_abort_all)
                break
            time.sleep(0.02)

        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        if self._loop_thread is not None and self._loop_thread.is_alive():
            self._loop_thread.join(timeout=2.0)

        if self._executor is not None:
            self._executor.shutdown(wait=False)

        left = max(0.0, deadline - time.monotonic())
        if self._started:
            HostingEnvironment.initiate_shutdown(left)
        self._stopped.set()

    def __enter__(self) -> HttpServer:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # ---------------- Internal tracking ----------------

    def _register_connection(self, conn: Connection) -> bool:
        with self._lock:
            if self._active_connections >= self._o.max_connections:
                self._log_message(f"Connection limit ({self._o.max_connections}) reached; connection refused.")
                return False
            self._connections.add(conn)
            self._active_connections += 1
            self._total_connections += 1
            return True

    def _unregister_connection(self, conn: Connection) -> None:
        with self._lock:
            if conn in self._connections:
                self._connections.discard(conn)
                self._active_connections -= 1

    def _enter_active_request(self) -> None:
        with self._lock:
            self._active_requests += 1

    def _leave_active_request(self) -> None:
        with self._lock:
            self._active_requests -= 1

    def _count_request(self) -> None:
        with self._lock:
            self._total_requests += 1

    def _log_message(self, message: str) -> None:
        log = self._o.log
        if log is None:
            return
        try:
            log(message)
        except Exception:
            pass

    def _report_error(self, context: HttpContext, ex: Exception) -> None:
        handler = self._o.on_unhandled_exception
        if handler is not None:
            try:
                handler(context, ex)
            except Exception:
                pass
        msg = f"Unhandled exception for {context.request.http_method} {context.request.raw_url}: {ex}"
        if handler is None and self._o.log is None:
            try:
                print(f"[pythonhttp] {msg}", file=sys.stderr)
            except Exception:
                pass
        else:
            self._log_message(msg)

    def _schedule_tls_reload(self) -> None:
        if self._stopping:
            return
        self._tls_timer = threading.Timer(self._o.tls_reload_interval, self._reload_certificates)
        self._tls_timer.daemon = True
        self._tls_timer.start()

    def _reload_certificates(self) -> None:
        for b in self._o.bindings:
            if self._stopping:
                return
            if b.cert_file is None:
                continue
            try:
                if b.reload_certificate():
                    self._log_message(f"Reloaded the TLS certificate for {b}")
                self._last_tls_error = None
            except Exception as ex:
                msg = f"Could not reload the TLS certificate for {b}, still using the old one: {ex}"
                if msg == self._last_tls_error:
                    continue
                self._last_tls_error = msg
                if self._o.log is not None:
                    self._log_message(msg)
                else:
                    try:
                        print(f"[pythonhttp] {msg}", file=sys.stderr)
                    except Exception:
                        pass
        self._schedule_tls_reload()
