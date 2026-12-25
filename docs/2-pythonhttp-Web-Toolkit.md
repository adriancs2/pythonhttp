# Tier 2 Deep Dive: `pythonhttp.web` (Content Toolkit & Classic Request/Response API)

> **Source Folder:** `src/pythonhttp/web/`
> **Package:** `pythonhttp.web` (re-exported from `pythonhttp`)
> **Dependencies:** Depends only on `pythonhttp.core` and the Python standard library.

---

## 1. Overview & Design Philosophy

`pythonhttp.web` sits directly above `pythonhttp.core` and provides the complete **application-facing HTTP object model and content toolkit**:

1. **Lazy, High-Performance Content Parsing**: URL percent-decoding, query strings (`application/x-www-form-urlencoded`), `multipart/form-data` file uploads, `Cookie` / `Set-Cookie` headers, `Cache-Control` policies, and range-capable static file serving are evaluated **lazily on first access**. A JSON handler that only checks `Request.path` pays zero CPU or memory cost for cookies, query strings, or form bodies.
2. **1:1 `cshttp` / Classic `Request` & `Response` API**: `HttpContext.current` (`contextvars.ContextVar`), `HttpRequest`, `HttpResponse`, `HttpCookie`, `HttpPostedFile`, `HttpCachePolicy`, `StaticFiles`, and `HostingEnvironment.map_path` mirror `cshttp` 1:1 in behaviour and security guarantees, using Pythonic `snake_case` naming.
3. **Transport-Independent (`IHttpResponseSink`)**: Because `HttpResponse` writes to a 3-member `IHttpResponseSink` protocol (`write`, `flush`, `is_connected`), handlers can be unit-tested completely in memory without opening any TCP sockets.

---

## 2. File Inventory (`src/pythonhttp/web/`)

| File | Public Types | Role |
| :--- | :--- | :--- |
| **`http_context.py`** | `HttpContext`, `HttpApplication`, `HttpServerUtility` | Ambient `HttpContext.current` (`contextvars.ContextVar`), per-request `items`, `server.map_path`, and `complete_request()`. |
| **`http_request.py`** | `HttpRequest`, `UnvalidatedRequestValues` | Lazy-parsed `path`, `query_string`, `form`, `files`, `cookies`, `headers`, `body_text`, `body_bytes`, `input_stream`, `server_variables`, `params`, `url`, and unified `Request["key"]` indexing. |
| **`http_response.py`** | `HttpResponse`, `IHttpResponseSink` | Buffered (`Content-Length`) or streaming (`Transfer-Encoding: chunked` via `flush()` / `buffer_output = False`) writer, plus `transmit_file` streaming files in 64 KB chunks from disk. |
| **`cookies_and_files.py`** | `HttpCookie`, `HttpCookieCollection`, `SameSiteMode`, `HttpPostedFile`, `HttpFileCollection` | RFC 6265 cookies (`http_only`, `secure`, `same_site`) and zero-copy `memoryview`-backed `HttpPostedFile` uploads. |
| **`multipart_parser.py`** | `MultipartParser` | RFC 7578 `multipart/form-data` parser supporting multiple file uploads, RFC 8187 `filename*` UTF-8 decoding, and part-count/header limits. |
| **`url_encoding.py`** | `PercentDecoder`, `UrlEncodedParser` | Byte-level percent-decoder and `application/x-www-form-urlencoded` parser. |
| **`http_utility.py`** | `html_encode`, `html_attribute_encode`, `html_decode`, `url_encode`, `url_path_encode`, `url_decode`, `parse_query_string`, `javascript_string_encode` | Encoding and escaping helpers matching `cshttp` / `System.Web.HttpUtility`. |
| **`http_cache_policy.py`** | `HttpCachePolicy`, `HttpCacheability` | `Response.cache` builder (`set_cacheability`, `set_max_age`, `set_no_store`, `set_etag`, `set_last_modified`, `set_expires`). |
| **`static_files.py`** | `StaticFiles`, `StaticFileOptions`, `MimeTypes` | Production static file server with `ETag`, `Last-Modified`, `304 Not Modified`, `206 Partial Content` / `416` byte ranges, `?v=` immutable cache-busting, and path-traversal/dot-file guards. |
| **`hosting.py`** | `HostingEnvironment` | `application_physical_path`, `map_path("~/...")` with root-escape protection, and graceful `background_work` tracking. |
| **`common.py`** | `HttpException`, `HttpResponseEndException`, `RequestSettings`, `RequestConnectionInfo`, `HttpValueCollection`, `HeaderValue`, `HttpUrl` | Status-code exceptions, body-parsing limits (`max_collection_keys = 1000`), and proxy-aware connection metadata. |

---

## 3. `HttpRequest`: Lazy Content Parsing

```python
from pythonhttp import Request, WebApp
import os

# 1. URL & Path (RFC 3986 percent-decoded)
method = Request.http_method            # "POST"
path = Request.path                     # "/files/my report.pdf"
raw_url = Request.raw_url               # "/files/my%20report.pdf?folder=docs"

# 2. Lazy-parsed collections
folder = Request.query_string["folder"] # None if absent
title = Request.form["title"]           # Parsed only on first access
sid = Request.cookies["ssid"].value if Request.cookies["ssid"] else None

# 3. Unified indexer (searches QueryString -> Form -> Cookies -> ServerVariables)
action = Request["action"]

# 4. Zero-copy multipart file uploads (RFC 7578)
upload = Request.files["document"]
if upload is not None and upload.content_length > 0:
    safe_name = os.path.basename(upload.file_name)
    upload.save_as(WebApp.map_path("~/App_Data/uploads/" + safe_name))

# 5. Raw request body
payload = Request.body_text             # Decoded once using content_encoding (UTF-8 default)
raw_bytes = Request.body_bytes          # Cached raw bytes
stream = Request.input_stream           # BytesIO over memoryview

# 6. Client IP & proxy resolution (after TrustedProxies validation)
client_ip = Request.user_host_address
is_https = Request.is_secure_connection
is_local = Request.is_local
```

---

## 4. `HttpResponse`: Buffered, Streaming Chunked, and `transmit_file`

1. **Buffered Mode (Default: `buffer_output = True`)**:
   * `Response.write(...)` and `Response.binary_write(...)` buffer output until the handler returns.
   * If an exception is raised before `flush()`, the server resets the response cleanly and sends a `400` or `500` error page.
   * When the handler finishes, `response.complete()` calculates the exact `Content-Length` (including any queued file segments) and sends the response over keep-alive.
2. **Streaming Chunked Mode (`Response.flush()` or `buffer_output = False`)**:
   * Calling `Response.flush()` immediately sends HTTP headers with `Transfer-Encoding: chunked` and streams each write in RFC 9112 chunk framing, terminating with `0\r\n\r\n` on completion.
   * When running inside `HttpServer`, `flush()` respects TCP socket backpressure so a fast handler writing to a slow client does not exhaust memory.
3. **Safe `Response.end()`**:
   * Completes and flushes the response, ignores any subsequent writes, and raises `HttpResponseEndException`, which `HttpServer` catches silently.

### `Response.transmit_file`: Two Modes

| Call Signature | Behaviour |
| :--- | :--- |
| `Response.transmit_file(path) -> bool` | **Smart file sender** for a file your code chose. Detects MIME type, sets `ETag` / `Last-Modified` / `Accept-Ranges`, answers `304`, and supports single byte ranges (`206` / `416`). Allows `GET`/`HEAD` only (`405` otherwise). Returns `False` if missing, hidden/system, unknown extension, or dot-prefixed name. Sets `Cache-Control` to `public, max-age=3600` (or `public, max-age=31536000, immutable` when `?v=` is present). |
| `Response.transmit_file(path, offset, length)` | **Raw range sender**: queues exactly that byte range (`length = -1` means to EOF) with no header or conditional logic. Raises `FileNotFoundError` if missing. |

Files are streamed from disk in 64 KB chunks at send time; whole files are never loaded into memory. `transmit_file` does not perform folder containment checks; for paths derived from the URL, use `StaticFiles.try_serve` or `StaticFiles.safe_combine`.

---

## 5. `StaticFiles`: Production Static Asset Serving

```python
from datetime import timedelta
from pythonhttp import StaticFileOptions, StaticFiles

# Simple one-liner inside your request handler:
if StaticFiles.try_serve("/css/", "css"):
    return
if StaticFiles.try_serve("/js/", "js"):
    return

# Or with custom policy:
opts = StaticFileOptions(
    "/assets/",
    "wwwroot/assets",
    max_age=timedelta(hours=1),
    immutable_when_versioned=True,  # ?v=... -> "public, max-age=31536000, immutable"
    version_query_key="v",
    use_validators=True,            # ETag & Last-Modified -> 304 Not Modified
    serve_unknown_file_types=False, # Blocks .py, .db, .env, .config, etc.
)
if StaticFiles.try_serve(opts):
    return
```

**Built-in Security & Protocol Features:**
* **Path Traversal Hardening**: Rejects `..`, backslashes (`\`), drive colons (`:`), NUL bytes, control characters, trailing dots/spaces (which Windows NTFS silently strips), non-regular files (directories and Windows device names like `CON`, `NUL`), hidden/system files, and dot-prefixed files/folders (`.git`, `.env`, `.env.json`) except `.well-known`.
* **Byte-Range Streaming (`206` / `416`)**: Supports video/audio seeking and resumable downloads (`Range`, `If-Range`), streaming directly from disk in 64 KB chunks.

---

## 6. In-Memory Handler Testing Without Sockets

```python
from pythonhttp import HttpContext, HttpRequest, HttpRequestParser, HttpResponse

class MemorySink:
    def __init__(self):
        self.data = bytearray()
    def write(self, data):
        self.data.extend(data)
    def flush(self):
        pass
    @property
    def is_connected(self):
        return True

raw = b"GET /echo?name=Adrian HTTP/1.1\r\nHost: localhost\r\n\r\n"
_, head = HttpRequestParser.parse_head(raw)
sink = MemorySink()
ctx = HttpContext(HttpRequest(head), HttpResponse(sink, head))

HttpContext.current = ctx
try:
    ctx.response.write("Hello " + (ctx.request.query_string["name"] or ""))
    ctx.response.complete()
finally:
    HttpContext.current = None

print(sink.data.decode("utf-8"))
```
