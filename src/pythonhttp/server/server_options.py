"""ServerOptions and ServerBinding for HttpServer."""

from __future__ import annotations

import ipaddress
import os
import ssl
from typing import TYPE_CHECKING, Callable

from ..core.http_chars import ParserOptions
from ..web.common import IPAddr, RequestConnectionInfo, RequestSettings
from ..web.hosting import HostingEnvironment

if TYPE_CHECKING:
    from ..web.http_context import HttpContext


class ServerBinding:
    """One listening endpoint. An SSLContext or PEM certificate makes it HTTPS."""

    def __init__(
        self,
        address: str = "0.0.0.0",
        port: int = 8080,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.address = address
        self.port = port
        self._base_ssl_context: ssl.SSLContext | None = ssl_context
        self._active_ssl_context: ssl.SSLContext | None = ssl_context
        self.cert_file: str | None = None
        self.key_file: str | None = None
        self._password: str | None = None
        self._loaded_cert: bytes | None = None
        self._loaded_key: bytes | None = None

    @property
    def ssl_context(self) -> ssl.SSLContext | None:
        return self._base_ssl_context

    @property
    def is_https(self) -> bool:
        return self._base_ssl_context is not None

    def load_certificate(
        self,
        cert_file: str,
        key_file: str | None = None,
        password: str | None = None,
    ) -> bool:
        """
        Loads PEM certificate (and optional separate key file) into a fresh SSLContext.
        Returns False when file contents have not changed since the last successful load.
        """
        root = HostingEnvironment.get_application_physical_path()
        c_path = cert_file if os.path.isabs(cert_file) else os.path.join(root, cert_file)
        k_path = None
        if key_file:
            k_path = key_file if os.path.isabs(key_file) else os.path.join(root, key_file)

        with open(c_path, "rb") as f:
            cert_bytes = f.read()
        key_bytes: bytes | None = None
        if k_path:
            with open(k_path, "rb") as f:
                key_bytes = f.read()

        if self._loaded_cert == cert_bytes and self._loaded_key == key_bytes and self._base_ssl_context is not None:
            return False

        new_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        new_ctx.load_cert_chain(certfile=c_path, keyfile=k_path, password=password)

        self._active_ssl_context = new_ctx
        if self._base_ssl_context is None:
            # Outer context delegates every new handshake to _active_ssl_context atomically via sni_callback.
            outer = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            outer.load_cert_chain(certfile=c_path, keyfile=k_path, password=password)

            def _sni_callback(ssl_obj: ssl.SSLObject, _server_name: str | None, _ctx: ssl.SSLContext) -> None:
                active = self._active_ssl_context
                if active is not None:
                    ssl_obj.context = active

            outer.sni_callback = _sni_callback
            self._base_ssl_context = outer

        self.cert_file = c_path
        self.key_file = k_path
        self._password = password
        self._loaded_cert = cert_bytes
        self._loaded_key = key_bytes
        return True

    def reload_certificate(self) -> bool:
        if not self.cert_file:
            return False
        return self.load_certificate(self.cert_file, self.key_file, self._password)

    def __str__(self) -> str:
        scheme = "https://" if self.is_https else "http://"
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"{scheme}{host}:{self.port}"


class ServerOptions:
    """Configuration options for HttpServer (matching cshttp defaults)."""

    def __init__(self) -> None:
        self.bindings: list[ServerBinding] = []
        self.parser: ParserOptions = ParserOptions()
        self.request: RequestSettings = RequestSettings()
        self.max_request_body_size: int = 30 * 1024 * 1024  # 30 MB
        self.max_connections: int = 10000
        self.max_requests_per_connection: int = 0
        self.keep_alive_timeout: float = 60.0
        self.request_headers_timeout: float = 30.0
        self.body_read_timeout: float = 30.0
        self.min_request_body_bytes_per_second: int = 240
        self.min_data_rate_grace_period: float = 5.0
        self.send_timeout: float = 60.0
        self.tls_handshake_timeout: float = 10.0
        self.tls_reload_interval: float = 600.0
        self.shutdown_timeout: float = 30.0
        self.trusted_proxies: list[IPAddr] = []
        self.server_header: str | None = None
        self.content_root: str | None = None
        self.detailed_errors: bool = False
        self.on_unhandled_exception: Callable[[HttpContext, Exception], None] | None = None
        self.log: Callable[[str], None] | None = None
        self.max_workers: int = max(32, (os.cpu_count() or 4) * 8)

    def listen_http(self, port: int, address: str = "0.0.0.0") -> ServerOptions:
        self.bindings.append(ServerBinding(address=address, port=port))
        return self

    def listen_https(
        self,
        port: int,
        cert_file: str | None = None,
        key_file: str | None = None,
        password: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        address: str = "0.0.0.0",
    ) -> ServerOptions:
        if ssl_context is not None:
            self.bindings.append(ServerBinding(address=address, port=port, ssl_context=ssl_context))
            return self
        if not cert_file:
            raise ValueError("cert_file or ssl_context is required.")
        binding = ServerBinding(address=address, port=port)
        binding.load_certificate(cert_file, key_file, password)
        self.bindings.append(binding)
        return self

    def add_trusted_proxy(self, address: str | IPAddr) -> ServerOptions:
        norm = RequestConnectionInfo.normalize(address)
        if norm is not None and norm not in self.trusted_proxies:
            self.trusted_proxies.append(norm)
        return self
