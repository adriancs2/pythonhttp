# Tier 1 Complete Reference: `pythonhttp.core` (The RFC 9112 Wire Engine)

> **Source Location:** `src/pythonhttp/core/`
> **Package:** `pythonhttp.core` (re-exported from `pythonhttp`)
> **Requirements:** Python 3.11+, zero external dependencies (standard library only).

---

## 1. Overview & Architecture

`pythonhttp.core` is the foundational tier of `pythonhttp`: a strict, resumable, byte-level **HTTP/1.1 wire parser, chunked transfer decoder, and response serializer** built directly against the same standards and security rules as `cshttp`:

* [RFC 9112: HTTP/1.1](https://www.rfc-editor.org/rfc/rfc9112)
* [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110)
* [RFC 3986: Uniform Resource Identifier (URI)](https://www.rfc-editor.org/rfc/rfc3986)
* [RFC 6265: HTTP State Management Mechanism (Cookies)](https://www.rfc-editor.org/rfc/rfc6265)
* [RFC 7578: Returning Values from Forms: multipart/form-data](https://www.rfc-editor.org/rfc/rfc7578)

### Design Principles

1. **Zero Socket / Network I/O**: The wire engine is purely computational. It knows nothing about sockets, `asyncio`, SSL, or files. You pass it incoming `bytes` or `bytearray` chunks; it validates, inspects, and yields structured message heads and body slices.
2. **Resumable on Incomplete Data**: `HttpRequestParser.parse_head` scans for delimiter bounds using C-level `bytes.find` before allocating strings or header objects. Until the terminating blank line (`\r\n\r\n`) arrives, it returns `HttpParseStatus.NEED_MORE_DATA`.
3. **Zero Regular Expressions (ReDoS Immune)**: Untrusted client byte streams are validated with C-level `bytes.translate(None, allowed_table)` calls in `HttpChars`, running at C speed with zero risk of Regular Expression Denial of Service (ReDoS).
4. **Active Request-Smuggling Defense**: Enforces RFC 9112 Section 6.3, rejecting `Transfer-Encoding` + `Content-Length` conflicts, conflicting duplicate `Content-Length` headers, bare CR injection, whitespace before `:`, and obsolete line folding (`obs-fold`).

---

## 2. File Inventory (`src/pythonhttp/core/`)

| Source File | Public Types | Architectural Role |
| :--- | :--- | :--- |
| **`http_request_parser.py`** | `HttpRequestParser` | Strict, resumable HTTP/1.x request-head parser (`parse_head`) and RFC comma-list splitter (`split_list`). |
| **`http_request_head.py`** | `HttpRequestHead`, `HttpParseResult`, `HttpParseStatus`, `HttpBodyKind`, `RequestTargetForm` | Parsed request line, headers, body framing resolution (`NONE`, `CONTENT_LENGTH`, `CHUNKED`), keep-alive decision, and `expect_continue` flag. |
| **`http_headers.py`** | `HttpHeaders`, `HttpHeader`, `KnownHeaders` | Wire-order-preserving header list with case-insensitive lookup and canonical header name interning (`KnownHeaders.find`). |
| **`chunked_decoder.py`** | `ChunkedDecoder`, `ChunkedStatus` | Incremental, zero-copy finite state machine for `Transfer-Encoding: chunked` (RFC 9112 Section 7.1). |
| **`http_response_writer.py`** | `HttpResponseWriter`, `HttpStatus`, `HttpDate` | Serializes HTTP/1.1 status lines, headers, chunk framing, and IMF-fixdate formatting with CRLF injection protection. |
| **`http_chars.py`** | `HttpChars`, `ParserOptions` | RFC 9110/9112 byte character-class tables (`is_token_bytes`, `is_field_value_bytes`, `is_target_bytes`, `is_safe_field_value`) and parser safety limits. |

---

## 3. Resumable Request-Head Parsing (`HttpRequestParser.parse_head`)

```python
from pythonhttp.core import HttpParseStatus, HttpRequestParser, ParserOptions

options = ParserOptions(
    max_request_line_length=8 * 1024,  # 414 URI Too Long if exceeded
    max_header_bytes=32 * 1024,        # 431 Request Header Fields Too Large
    max_header_count=100,              # 431 if exceeded
    allow_bare_lf=False,               # Strict CRLF enforcement
)

result, head = HttpRequestParser.parse_head(buf, offset=0, count=len(buf), options=options)

if result.status == HttpParseStatus.NEED_MORE_DATA:
    # Keep buffer intact, read more bytes, and call parse_head again
    pass
elif result.status == HttpParseStatus.ERROR:
    # Reply with result.error_status_code (400, 414, 417, 431, 501, 505) and close socket
    print(f"[HTTP {result.error_status_code}] {result.error_message}")
elif result.status == HttpParseStatus.COMPLETE:
    del buf[:result.consumed]
    print(head.method, head.path, head.query, head.version, head.host, head.keep_alive, head.body_kind)
```

---

## 4. Message Models & Structures

### `HttpRequestHead`

| Attribute | Type | Description |
| :--- | :--- | :--- |
| `method` | `str` | HTTP method verb (`"GET"`, `"POST"`, `"PUT"`, `"DELETE"`, etc.). Common methods are interned. |
| `target` | `str` | Exact request target as received on the wire (`"/index.html?ref=1"`). |
| `target_form` | `RequestTargetForm` | `ORIGIN` (`/path`), `ABSOLUTE` (`http://...`), or `ASTERISK` (`*`, OPTIONS only). |
| `path` | `str` | Extracted raw (not percent-decoded) URI path component. |
| `query` | `str \| None` | Extracted raw query string (without `?`), or `None` if absent. |
| `version` | `str` | `"HTTP/1.1"` or `"HTTP/1.0"` (`HTTP/1.2+` is treated as `HTTP/1.1` per RFC 9110 Section 2.5). |
| `headers` | `HttpHeaders` | Wire-ordered header collection. |
| `host` | `str` | Validated `Host` authority (from absolute-form target or `Host` header). |
| `keep_alive` | `bool` | Resolved connection lifetime (`True` for keep-alive, `False` for close). |
| `expect_continue` | `bool` | `True` if `Expect: 100-continue` was sent on HTTP/1.1. |
| `body_kind` | `HttpBodyKind` | `NONE`, `CONTENT_LENGTH`, or `CHUNKED`. |
| `content_length` | `int` | Declared body length in bytes (`0` for `NONE`, `-1` for `CHUNKED`). |

### `HttpHeaders`

* `headers["Host"]` or `headers.get_combined("Host")`: returns all values joined with `", "`, or `None`.
* `headers.get("Host")`: returns the first value, or `None`.
* `headers.get_all("Set-Cookie")`: returns a `list[str]` without comma-merging.
* `headers.add(name, value)`, `headers.set(name, value)`, `headers.remove(name)`, `headers.contains(name)`, `headers.count_of(name)`.

---

## 5. Incremental Zero-Copy `ChunkedDecoder`

```python
from pythonhttp.core import ChunkedDecoder, ChunkedStatus

decoder = ChunkedDecoder(max_line_length=4096, max_trailer_bytes=16 * 1024, allow_bare_lf=False)
out = bytearray()

while True:
    status, consumed, data_offset, data_count = decoder.decode(buf, 0, len(buf))
    if status == ChunkedStatus.DATA:
        out.extend(buf[data_offset : data_offset + data_count])
        del buf[:consumed]
        continue
    del buf[:consumed]
    if status == ChunkedStatus.COMPLETE:
        break
    if status == ChunkedStatus.NEED_MORE_DATA:
        break
    if status == ChunkedStatus.ERROR:
        raise ValueError(f"Chunked decode error: {decoder.error_message}")
```

---

## 6. Response Serialization (`HttpResponseWriter`)

```python
from pythonhttp.core import HttpDate, HttpHeaders, HttpResponseWriter

headers = HttpHeaders()
headers.add("Date", HttpDate.format())
headers.add("Content-Type", "text/html; charset=utf-8")
headers.add("Content-Length", str(len(body_bytes)))
headers.add("Connection", "keep-alive")

# Raises ValueError if any header name is not a token or any value contains CR, LF, NUL, or control chars.
head_bytes = HttpResponseWriter.build_head(200, "OK", headers)
```

Chunked response helpers:
* `HttpResponseWriter.encode_chunk_header(length)`: returns `b"{hex}\r\n"`.
* `HttpResponseWriter.LAST_CHUNK`: `b"0\r\n\r\n"`.
* `HttpResponseWriter.CONTINUE_100`: `b"HTTP/1.1 100 Continue\r\n\r\n"`.

---

## 7. Security Specifications & Defenses

| Attack Vector | RFC Reference | `pythonhttp.core` Enforcement | Error Code |
| :--- | :--- | :--- | :---: |
| **TE.CL / CL.TE Smuggling** | RFC 9112 Section 6.3 | Requests with both `Transfer-Encoding` and `Content-Length` are rejected immediately. | `400` |
| **Duplicate `Content-Length`** | RFC 9112 Section 6.3 | Conflicting values are rejected; identical duplicates are safely collapsed. | `400` |
| **Whitespace Before Colon** | RFC 9112 Section 5.1 | `Header-Name : value` is rejected. | `400` |
| **Obsolete Line Folding (`obs-fold`)** | RFC 9112 Section 5.2 | Header continuations starting with SP/HTAB are rejected. | `400` |
| **Bare CR / LF Injection** | RFC 9112 Section 2.2 | Bare `\r` is rejected everywhere. Bare `\n` is rejected unless `allow_bare_lf=True`. | `400` |
| **Header Injection / Response Splitting** | RFC 9110 | Outbound header names and values are validated by `HttpResponseWriter.validate_header`. | `ValueError` |
| **URI & Header Flooding** | RFC 9112 | `max_request_line_length` (8 KB), `max_header_bytes` (32 KB), `max_header_count` (100). | `414` / `431` |
| **ReDoS** | N/A | Zero regular expressions on untrusted byte input. | Immune |
