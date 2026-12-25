"""Application-facing HttpRequest with lazy content parsing."""

from __future__ import annotations

import codecs
import io
import ipaddress

from ..core.http_request_head import HttpRequestHead, RequestTargetForm
from .common import (
    HeaderValue,
    HttpException,
    HttpUrl,
    HttpValueCollection,
    RequestConnectionInfo,
    RequestSettings,
    SHARED_REQUEST_SETTINGS,
)
from .cookies_and_files import HttpCookieCollection, HttpFileCollection
from .hosting import HostingEnvironment
from .multipart_parser import MultipartParser
from .url_encoding import PercentDecoder, UrlEncodedParser


class HttpRequest:
    """
    The request as an application sees it. Member names follow cshttp / System.Web.
    Collections are parsed lazily on first access.
    """

    def __init__(
        self,
        head: HttpRequestHead,
        body: bytes | bytearray | None = None,
        body_offset: int = 0,
        body_length: int | None = None,
        connection: RequestConnectionInfo | None = None,
        settings: RequestSettings | None = None,
    ) -> None:
        if head is None:
            raise ValueError("head is required")
        self._head = head
        if body is None:
            self._body: bytes | bytearray = b""
            self._body_offset = 0
            self._body_length = 0
        else:
            self._body = body
            self._body_offset = body_offset
            self._body_length = (len(body) - body_offset) if body_length is None else body_length
        self._conn = connection if connection is not None else RequestConnectionInfo()
        self._settings = settings if settings is not None else SHARED_REQUEST_SETTINGS

        self._path: str | None = None
        self._url: HttpUrl | None = None
        self._query: HttpValueCollection | None = None
        self._form: HttpValueCollection | None = None
        self._files: HttpFileCollection | None = None
        self._cookies: HttpCookieCollection | None = None
        self._headers: HttpValueCollection | None = None
        self._server_variables: HttpValueCollection | None = None
        self._params: HttpValueCollection | None = None
        self._input_stream: io.BytesIO | None = None
        self._body_bytes: bytes | None = None
        self._body_text: str | None = None
        self._content_encoding: str | None = None
        self._unvalidated: UnvalidatedRequestValues | None = None
        self._body_error: HttpException | None = None

    @property
    def head(self) -> HttpRequestHead:
        return self._head

    @property
    def connection(self) -> RequestConnectionInfo:
        return self._conn

    @property
    def http_method(self) -> str:
        return self._head.method

    @property
    def request_type(self) -> str:
        return self._head.method

    @property
    def path(self) -> str:
        """Percent-decoded path, e.g. '/files/a b'. ('+' is not a space in paths.) Trailing slashes trimmed except '/'."""
        if self._path is None:
            if self._head.target_form == RequestTargetForm.ASTERISK:
                self._path = "*"
            else:
                decoded = PercentDecoder.decode_str(self._head.path, False, "utf-8") or ""
                if len(decoded) > 1 and decoded.endswith("/"):
                    decoded = decoded.rstrip("/")
                    if not decoded:
                        decoded = "/"
                self._path = decoded
        return self._path

    @property
    def file_path(self) -> str:
        return self.path

    @property
    def current_execution_file_path(self) -> str:
        return self.path

    @property
    def app_relative_current_execution_file_path(self) -> str:
        return "~" + self.path

    @property
    def path_info(self) -> str:
        return ""

    @property
    def application_path(self) -> str:
        return "/"

    @property
    def raw_url(self) -> str:
        """Raw path and query as sent, e.g. '/a%20b?x=1'."""
        if self._head.target_form == RequestTargetForm.ABSOLUTE:
            return self._head.path if self._head.query is None else f"{self._head.path}?{self._head.query}"
        return self._head.target

    @property
    def url(self) -> HttpUrl:
        if self._url is None:
            scheme = "https" if self.is_secure_connection else "http"
            host = self._head.host
            if not host:
                local = self._conn.local_address
                local_str = str(local) if local is not None else "127.0.0.1"
                if ":" in local_str:
                    local_str = f"[{local_str}]"
                host = f"{local_str}:{self._conn.local_port}"
            try:
                self._url = HttpUrl(f"{scheme}://{host}{self.raw_url}")
            except Exception:
                self._url = HttpUrl(f"{scheme}://localhost/")
        return self._url

    @property
    def query_string(self) -> HttpValueCollection:
        if self._query is None:
            c = HttpValueCollection()
            UrlEncodedParser.parse_str(self._head.query, c, "utf-8", self._settings.max_collection_keys)
            c.make_read_only()
            self._query = c
        return self._query

    @property
    def form(self) -> HttpValueCollection:
        if self._form is None:
            self._parse_body()
        assert self._form is not None
        return self._form

    @property
    def files(self) -> HttpFileCollection:
        if self._files is None:
            self._parse_body()
        assert self._files is not None
        return self._files

    @property
    def cookies(self) -> HttpCookieCollection:
        if self._cookies is None:
            c = HttpCookieCollection()
            for h in self._head.headers.get_all("Cookie"):
                HttpCookieCollection.parse_into(h, c)
            self._cookies = c
        return self._cookies

    @property
    def headers(self) -> HttpValueCollection:
        if self._headers is None:
            c = HttpValueCollection()
            for h in self._head.headers:
                c.add(h.name, h.value)
            c.make_read_only()
            self._headers = c
        return self._headers

    @property
    def server_variables(self) -> HttpValueCollection:
        if self._server_variables is None:
            c = HttpValueCollection()
            c.add("REMOTE_ADDR", self.user_host_address)
            c.add("REMOTE_HOST", self.user_host_address)
            c.add("REMOTE_PORT", str(self._conn.remote_port))
            c.add("LOCAL_ADDR", _address_str(self._conn.local_address))
            c.add("SERVER_PORT", str(self._conn.local_port))
            c.add("SERVER_NAME", self.url.host)
            c.add("SERVER_PROTOCOL", self._head.version)
            c.add("HTTPS", "on" if self.is_secure_connection else "off")
            c.add("REQUEST_METHOD", self.http_method)
            c.add("QUERY_STRING", self._head.query or "")
            c.add("URL", self.path)
            c.add("PATH_INFO", self.path)
            c.add("SCRIPT_NAME", self.path)
            c.add("CONTENT_TYPE", self.content_type)
            c.add("CONTENT_LENGTH", str(self._body_length))
            for h in self._head.headers:
                c.add("HTTP_" + h.name.upper().replace("-", "_"), h.value)
            c.make_read_only()
            self._server_variables = c
        return self._server_variables

    @property
    def params(self) -> HttpValueCollection:
        if self._params is None:
            c = HttpValueCollection()
            c.add_collection(self.query_string)
            c.add_collection(self.form)
            cookies = self.cookies
            for i in range(cookies.count):
                ck = cookies[i]
                if ck is not None:
                    c.add(ck.name, ck.value)
            c.add_collection(self.server_variables)
            c.make_read_only()
            self._params = c
        return self._params

    def __getitem__(self, key: str) -> str | None:
        v = self.query_string[key]
        if v is not None:
            return v
        v = self.form[key]
        if v is not None:
            return v
        cookie = self.cookies[key]
        if cookie is not None:
            return cookie.value
        return self.server_variables[key]

    @property
    def unvalidated(self) -> UnvalidatedRequestValues:
        if self._unvalidated is None:
            self._unvalidated = UnvalidatedRequestValues(self)
        return self._unvalidated

    @property
    def content_type(self) -> str:
        return self._head.headers.get("Content-Type") or ""

    @property
    def content_length(self) -> int:
        return self._body_length

    @property
    def total_bytes(self) -> int:
        return self._body_length

    @property
    def content_encoding(self) -> str:
        if self._content_encoding is None:
            enc = "utf-8"
            charset = HeaderValue.get_parameter(self.content_type, "charset")
            if charset:
                cand = charset.strip()
                try:
                    codecs.lookup(cand)
                    enc = cand
                except LookupError:
                    enc = "utf-8"
            self._content_encoding = enc
        return self._content_encoding

    @content_encoding.setter
    def content_encoding(self, value: str) -> None:
        self._content_encoding = value

    @property
    def input_stream(self) -> io.BytesIO:
        if self._input_stream is None:
            view = memoryview(self._body)[self._body_offset : self._body_offset + self._body_length]
            self._input_stream = io.BytesIO(view)
        return self._input_stream

    @property
    def body_bytes(self) -> bytes:
        if self._body_bytes is None:
            if self._body_length == 0:
                self._body_bytes = b""
            else:
                self._body_bytes = bytes(self._body[self._body_offset : self._body_offset + self._body_length])
        return self._body_bytes

    @property
    def body_text(self) -> str:
        if self._body_text is None:
            if self._body_length == 0:
                self._body_text = ""
            else:
                self._body_text = bytes(
                    self._body[self._body_offset : self._body_offset + self._body_length]
                ).decode(self.content_encoding, errors="replace")
        return self._body_text

    def binary_read(self, count: int) -> bytes:
        if count < 0 or count > self._body_length:
            raise ValueError("count out of range")
        return self.input_stream.read(count)

    @property
    def is_secure_connection(self) -> bool:
        return self._conn.is_secure

    @property
    def user_host_address(self) -> str:
        return _address_str(self._conn.remote_address)

    @property
    def is_local(self) -> bool:
        addr = RequestConnectionInfo.normalize(self._conn.remote_address)
        return addr is not None and addr.is_loopback

    @property
    def is_authenticated(self) -> bool:
        return False

    @property
    def user_agent(self) -> str | None:
        return self._head.headers.get("User-Agent")

    @property
    def url_referrer(self) -> HttpUrl | None:
        ref = self._head.headers.get("Referer")
        if not ref:
            return None
        try:
            u = HttpUrl(ref)
            return u if u.scheme in ("http", "https") else None
        except Exception:
            return None

    @property
    def accept_types(self) -> list[str] | None:
        return self._split_header("Accept")

    @property
    def user_languages(self) -> list[str] | None:
        return self._split_header("Accept-Language")

    def map_path(self, virtual_path: str) -> str:
        return HostingEnvironment.map_path(virtual_path)

    def _parse_body(self) -> None:
        if self._body_error is not None:
            raise HttpException(self._body_error.status_code, self._body_error.message, self._body_error)
        form = HttpValueCollection()
        files = HttpFileCollection()
        try:
            if self._body_length > 0:
                media_type = HeaderValue.get_media_type(self.content_type)
                if media_type == "application/x-www-form-urlencoded":
                    UrlEncodedParser.parse_bytes(
                        self._body,
                        self._body_offset,
                        self._body_length,
                        form,
                        self.content_encoding,
                        self._settings.max_collection_keys,
                    )
                elif media_type == "multipart/form-data":
                    MultipartParser.parse(
                        self._body,
                        self._body_offset,
                        self._body_length,
                        HeaderValue.get_parameter(self.content_type, "boundary"),
                        self.content_encoding,
                        form,
                        files,
                        self._settings,
                    )
        except HttpException as ex:
            self._body_error = ex
            raise
        form.make_read_only()
        self._form = form
        self._files = files

    def _split_header(self, name: str) -> list[str] | None:
        v = self._head.headers.get_combined(name)
        if v is None:
            return None
        return [p.strip() for p in v.split(",")]


class UnvalidatedRequestValues:
    """Same surface as cshttp's UnvalidatedRequestValues."""

    def __init__(self, request: HttpRequest) -> None:
        self._r = request

    @property
    def form(self) -> HttpValueCollection:
        return self._r.form

    @property
    def query_string(self) -> HttpValueCollection:
        return self._r.query_string

    @property
    def headers(self) -> HttpValueCollection:
        return self._r.headers

    @property
    def cookies(self) -> HttpCookieCollection:
        return self._r.cookies

    @property
    def files(self) -> HttpFileCollection:
        return self._r.files

    @property
    def path(self) -> str:
        return self._r.path

    @property
    def raw_url(self) -> str:
        return self._r.raw_url

    @property
    def url(self) -> HttpUrl:
        return self._r.url

    def __getitem__(self, key: str) -> str | None:
        return self._r[key]


def _address_str(addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> str:
    norm = RequestConnectionInfo.normalize(addr)
    return "" if norm is None else str(norm)
