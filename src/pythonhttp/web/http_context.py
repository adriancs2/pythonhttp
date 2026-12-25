"""Per-request HttpContext with ContextVar ambient current context."""

from __future__ import annotations

import socket
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .hosting import HostingEnvironment
from . import http_utility

if TYPE_CHECKING:
    from .http_request import HttpRequest
    from .http_response import HttpResponse

_current_context: ContextVar[HttpContext | None] = ContextVar("pythonhttp_current_context", default=None)


class _HttpContextMeta(type):
    @property
    def current(cls) -> HttpContext | None:
        return _current_context.get()

    @current.setter
    def current(cls, value: HttpContext | None) -> None:
        _current_context.set(value)


class HttpContext(metaclass=_HttpContextMeta):
    """
    Per-request context with the System.Web / cshttp shape.
    HttpContext.current uses contextvars.ContextVar so it flows safely across threads and asyncio tasks.
    """

    def __init__(self, request: HttpRequest, response: HttpResponse) -> None:
        if request is None:
            raise ValueError("request is required")
        if response is None:
            raise ValueError("response is required")
        self._request = request
        self._response = response
        self._items: dict[Any, Any] | None = None
        self._application: HttpApplication | None = None
        self._server: HttpServerUtility | None = None
        self.timestamp = datetime.now()
        self.is_request_completed = False

    @property
    def request(self) -> HttpRequest:
        return self._request

    @property
    def response(self) -> HttpResponse:
        return self._response

    @property
    def items(self) -> dict[Any, Any]:
        if self._items is None:
            self._items = {}
        return self._items

    @property
    def application_instance(self) -> HttpApplication:
        if self._application is None:
            self._application = HttpApplication(self)
        return self._application

    @property
    def server(self) -> HttpServerUtility:
        if self._server is None:
            self._server = HttpServerUtility()
        return self._server


class HttpApplication:
    """Minimal stand-in for System.Web.HttpApplication."""

    def __init__(self, context: HttpContext) -> None:
        self._context = context

    @property
    def context(self) -> HttpContext:
        return self._context

    @property
    def request(self) -> HttpRequest:
        return self._context.request

    @property
    def response(self) -> HttpResponse:
        return self._context.response

    def complete_request(self) -> None:
        self._context.is_request_completed = True


class HttpServerUtility:
    """Server utility helpers matching cshttp HttpServerUtility."""

    def __init__(self) -> None:
        self.script_timeout: int = 0

    @property
    def machine_name(self) -> str:
        return socket.gethostname()

    def map_path(self, path: str) -> str:
        return HostingEnvironment.map_path(path)

    def html_encode(self, s: object) -> str:
        return http_utility.html_encode(s)

    def html_decode(self, s: str | None) -> str | None:
        return http_utility.html_decode(s)

    def url_encode(self, s: str | None) -> str | None:
        return http_utility.url_encode(s)

    def url_decode(self, s: str | None) -> str | None:
        return http_utility.url_decode(s)

    def url_path_encode(self, s: str | None) -> str | None:
        return http_utility.url_path_encode(s)
