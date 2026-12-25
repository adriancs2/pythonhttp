"""Beginner-friendly WebApp entry point and ambient Request / Response proxies."""

from __future__ import annotations

import os
import ssl
import threading
from typing import Any, Callable, Sequence

from ..web.hosting import HostingEnvironment
from ..web.http_context import HttpContext
from ..web.http_request import HttpRequest
from ..web.http_response import HttpResponse
from ..web import http_utility
from .http_server import HttpServer
from .server_options import ServerBinding, ServerOptions


class _WebAppMeta(type):
    @property
    def options(cls) -> ServerOptions:
        if cls._options is None:
            cls._options = ServerOptions()
            cls._options.content_root = os.getcwd()
        return cls._options

    @options.setter
    def options(cls, value: ServerOptions) -> None:
        cls._options = value

    @property
    def content_root(cls) -> str:
        opts = cls.options
        if not opts.content_root:
            opts.content_root = os.getcwd()
        return opts.content_root

    @content_root.setter
    def content_root(cls, value: str) -> None:
        cls.options.content_root = value
        if value:
            HostingEnvironment.set_application_physical_path(value)

    @property
    def application_physical_path(cls) -> str:
        return HostingEnvironment.get_application_physical_path()

    @property
    def port(cls) -> int:
        return cls._port

    @port.setter
    def port(cls, value: int) -> None:
        _validate_port(value)
        cls._port = value
        cls._ports = [value]

    @property
    def ports(cls) -> list[int]:
        return list(cls._ports) if cls._ports is not None else [cls._port]

    @ports.setter
    def ports(cls, value: Sequence[int]) -> None:
        if not value:
            raise ValueError("At least one port must be specified.")
        for p in value:
            _validate_port(p)
        cls._ports = list(value)
        cls._port = cls._ports[0]


class WebApp(metaclass=_WebAppMeta):
    """
    Minimal-ceremony entry point for running a pythonhttp web application,
    plus MapPath, BackgroundWork, and HTML/URL encoding helpers matching cshttp.
    """

    _port: int = 8080
    _ports: list[int] | None = None
    _options: ServerOptions | None = None
    address: str = "127.0.0.1"
    use_environment_port: bool = True
    _https_factory: Callable[[], ServerBinding] | None = None
    _https_binding: ServerBinding | None = None

    @classmethod
    def use_https(
        cls,
        cert_file: str | None = None,
        key_file: str | None = None,
        password: str | None = None,
        port: int = 443,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        _validate_port(port)
        if ssl_context is not None:
            cls._https_factory = lambda: ServerBinding(address=cls.address or "127.0.0.1", port=port, ssl_context=ssl_context)
            return
        if not cert_file:
            raise ValueError("cert_file or ssl_context is required.")

        def _make() -> ServerBinding:
            b = ServerBinding(address=cls.address or "127.0.0.1", port=port)
            b.load_certificate(cert_file, key_file, password)
            return b

        cls._https_factory = _make

    @classmethod
    def run(cls, port_or_handler: int | Sequence[int] | Callable[[], None], handler: Callable[[], None] | None = None) -> None:
        if callable(port_or_handler) and handler is None:
            ports = cls.ports
            fn = port_or_handler
        elif isinstance(port_or_handler, int) and callable(handler):
            _validate_port(port_or_handler)
            cls._port = port_or_handler
            cls._ports = [port_or_handler]
            ports = [port_or_handler]
            fn = handler
        elif isinstance(port_or_handler, Sequence) and callable(handler):
            ports = list(port_or_handler)
            fn = handler
        else:
            raise TypeError("Usage: WebApp.run(handler), WebApp.run(port, handler), or WebApp.run(ports, handler)")

        options = cls.options
        secure = [b for b in options.bindings if b.is_https and b is not cls._https_binding]
        if not ports and cls._https_factory is None and not secure:
            raise ValueError("At least one port must be specified.")

        if not options.content_root:
            options.content_root = os.getcwd()

        bind_addr = cls.address or "127.0.0.1"
        effective_ports = list(ports)

        if cls.use_environment_port:
            env_port, env_addr, trust_loopback = cls.try_resolve_environment_binding()
            if env_port is not None:
                effective_ports = [env_port]
                cls._port = env_port
                cls._ports = effective_ports
                if env_addr:
                    bind_addr = env_addr
                if trust_loopback:
                    options.add_trusted_proxy("127.0.0.1")
                    options.add_trusted_proxy("::1")

        options.bindings.clear()
        for p in effective_ports:
            _validate_port(p)
            options.listen_http(p, bind_addr)
        options.bindings.extend(secure)
        if cls._https_factory is not None:
            cls._https_binding = cls._https_factory()
            options.bindings.append(cls._https_binding)

        server = HttpServer(options)

        def _on_started() -> None:
            if server.local_endpoints:
                cls._port = server.local_endpoints[0][1]
            urls: list[str] = []
            for i, b in enumerate(options.bindings):
                is_any = b.address in ("0.0.0.0", "::", "")
                scheme = "https://" if b.is_https else "http://"
                host = "*" if is_any else "localhost"
                real_port = server.local_endpoints[i][1] if i < len(server.local_endpoints) else b.port
                urls.append(f"{scheme}{host}:{real_port}/")
            print(f"Server running at {', '.join(urls)} (Press Ctrl+C to stop)")

        server.run(lambda _ctx: fn(), on_started=_on_started)

    @staticmethod
    def try_resolve_environment_binding() -> tuple[int | None, str | None, bool]:
        env_port = _parse_env_port(os.environ.get("PORT"))
        if env_port is not None:
            return env_port, "0.0.0.0", True
        return None, None, False

    # HostingEnvironment forwards
    map_path = staticmethod(HostingEnvironment.map_path)
    set_application_physical_path = staticmethod(HostingEnvironment.set_application_physical_path)
    begin_hosting = staticmethod(HostingEnvironment.begin_hosting)
    background_work = staticmethod(HostingEnvironment.background_work)
    initiate_shutdown = staticmethod(HostingEnvironment.initiate_shutdown)

    # Encoding helpers
    html_encode = staticmethod(http_utility.html_encode)
    html_attribute_encode = staticmethod(http_utility.html_attribute_encode)
    html_decode = staticmethod(http_utility.html_decode)
    url_encode = staticmethod(http_utility.url_encode)
    url_path_encode = staticmethod(http_utility.url_path_encode)
    url_decode = staticmethod(http_utility.url_decode)
    parse_query_string = staticmethod(http_utility.parse_query_string)
    javascript_string_encode = staticmethod(http_utility.javascript_string_encode)


class _AmbientRequest:
    """Ambient proxy to HttpContext.current.request (matches cshttp's static Request.*)."""

    @property
    def current(self) -> HttpRequest:
        ctx = HttpContext.current
        if ctx is None:
            raise RuntimeError("Request is only available during an active HTTP request.")
        return ctx.request

    def __getattr__(self, name: str) -> Any:
        return getattr(self.current, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.current, name, value)

    def __getitem__(self, key: str) -> str | None:
        return self.current[key]


class _AmbientResponse:
    """Ambient proxy to HttpContext.current.response (matches cshttp's static Response.*)."""

    @property
    def current(self) -> HttpResponse:
        ctx = HttpContext.current
        if ctx is None:
            raise RuntimeError("Response is only available during an active HTTP request.")
        return ctx.response

    def complete_request(self) -> None:
        ctx = HttpContext.current
        if ctx is None:
            raise RuntimeError("Response is only available during an active HTTP request.")
        ctx.application_instance.complete_request()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.current, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.current, name, value)


Request = _AmbientRequest()
Response = _AmbientResponse()


def _validate_port(port: int) -> None:
    if port < 0 or port > 65535:
        raise ValueError("Port must be between 0 and 65535.")


def _parse_env_port(value: str | None) -> int | None:
    if not value:
        return None
    s = value.strip()
    if s.isdigit():
        p = int(s)
        if 0 < p <= 65535:
            return p
    return None
