# Python Web Architecture Reference for `pythonhttp`

## Overview & Core Principles

This reference defines the **Pageless Web Architecture** for building production Python web applications on **`pythonhttp`** (Python 3.11+, zero third-party dependencies).

* **Core Model**: Full HTML documents are rendered directly in Python using plain f-strings / list joins + `Response.write`, dispatched from a central `on_request()` router in `app.py`.
* **No Heavy Framework Layer**: No template-engine magic, no ORM lock-in, no WSGI/ASGI boilerplate, and zero external packages required.
* **Dual Hosting**: The same application runs as a standalone web server (`WebApp.run(8080, on_request)`), behind Nginx/IIS reverse proxies (`TrustedProxies`), or embedded inside a desktop/background Python service (`HttpServer(options).start(...)`).

### Architectural Constraints & Compensations
* **Process-Local Session**: In-memory session state is lost on process restart. Use an `lsid` cookie backed by your database (`login_sessions` storing a SHA-256 token hash) to rehydrate logged-in users automatically on `AppSession.try_restore_from_cookie()`.
* **Synchronous Request Handlers**: Handlers execute straight through on `ThreadPoolExecutor` worker threads while `asyncio` (IOCP on Windows, epoll on Linux) holds idle keep-alive sockets with zero worker threads. Keep request work short and offload long-running jobs to `WebApp.background_work(fn)`.
* **HTTP-Free Business Logic**: Keep database access and domain logic in plain repository/service modules with no `pythonhttp` imports so core logic can be unit-tested directly outside HTTP.

---

## Entry Point, Static Files & Routing (`app.py`)

Every incoming request enters `on_request()`. Guard private folders, serve static files via `StaticFiles.safe_combine` + `Response.transmit_file` (or `StaticFiles.try_serve`), restore session state, and route by `path`. Every feature uses **two routes**: a page handler (`/books`) and an API handler (`/bookapi`).

```python
from pythonhttp import Request, Response, StaticFiles, WebApp
from engine.app_session import AppSession
from rh import home_page, book_page, book_page_api, user_profile_page, book_detail_page, not_found_page

STATIC_FOLDERS = ("css", "js", "assets")

def on_request() -> None:
    path = Request.path.lower().strip().rstrip("/")
    if not path:
        path = "/"

    # 1. Block private/internal folders
    if path.startswith("/app_data") or path.startswith("/engine") or path.startswith("/rh"):
        not_found_page.handle_request()
        return

    # 2. Static file handler (safe_combine returns None if the path leaves its folder)
    folder = next((f for f in STATIC_FOLDERS if path.startswith(f"/{f}/")), None)
    if folder is not None or path == "/favicon.ico":
        file_path = (
            StaticFiles.safe_combine(WebApp.map_path(f"~/{folder}"), path[len(folder) + 2 :])
            if folder is not None
            else WebApp.map_path("~/favicon.ico")
        )
        has_version = bool(Request.query_string["v"])
        Response.set_header(
            "Cache-Control",
            "public, max-age=31536000, immutable" if has_version else "public, no-cache",
        )
        if not Response.transmit_file(file_path):
            not_found_page.handle_request()
        return

    # 3. Rehydrate persistent login session if needed
    AppSession.try_restore_from_cookie()

    # 4. Application route dispatch
    if path in ("/", "/home"):
        home_page.handle_request()
        return
    if path == "/books":
        book_page.handle_request()
        return
    if path == "/bookapi":
        book_page_api.handle_request()
        return

    # 5. Prefix routes for parameterized URLs
    if path.startswith("/u/"):
        user_profile_page.handle_request(path[3:])
        return
    if path.startswith("/book/"):
        book_detail_page.handle_request(path[6:])
        return

    not_found_page.handle_request()

if __name__ == "__main__":
    WebApp.options.max_request_body_size = 10 * 1024 * 1024  # 10 MB upload cap
    WebApp.run(8080, on_request)
```

> **Checking the start of the URL is not enough.** `Request.path` is already percent-decoded, so `/js/..%2fapp_data/config.json` arrives as `/js/../app_data/config.json`. Always resolve static files against their own folder with `StaticFiles.safe_combine()` (or serve them with `StaticFiles.try_serve()`), never against the application root.

---

## Custom Session State (`AppSession`)

* **Architecture Model**: `ssid` cookie -> in-process lock-guarded `dict` (RAM) -> persistent `login_sessions` DB record referenced by the `lsid` cookie.
* **Cookie Flags**: Use `HttpCookie` with `http_only=True`, `secure=Request.is_secure_connection`, and `same_site=SameSiteMode.LAX`.
* **Lifecycle**: Issue a new `ssid` on login. Roll expiry forward only when remaining lifetime is less than 1/12 of the window.

---

## Project Layout

```text
/app.py                       <-- Entry point, static files & routing
/engine/
    config.py                 <-- Connection string & app settings
    api_helper.py             <-- Shared JSON/HTML response & Cache-Control helpers
    guard.py                  <-- Auth / ownership guards
    static_asset.py           <-- Cache-busting asset tag generator
    page_template.py          <-- Master HTML shell
    app_session.py            <-- ssid/lsid session store
    models/
        book.py               <-- Plain dataclasses / models
/rh/
    home_page.py              <-- Page handlers (1 handler per file)
    book_page.py
    book_page_api.py          <-- API handlers
    not_found_page.py
/css/ (site.css, books.css, components/book-picker.css)
/js/  (site.js, books.js, components/book-picker.js)
/App_Data/uploads/            <-- Private uploaded files (never served directly)
```

---

## API & JSON Standards (`api_helper.py`)

```python
import json
from pythonhttp import Request, Response

class ApiHelper:
    @staticmethod
    def get_base_url() -> str:
        url = Request.url
        return f"{url.scheme}://{url.authority}"

    @staticmethod
    def write_html(html: str, status_code: int = 200, public_cacheable: bool = False) -> None:
        Response.status_code = status_code
        Response.content_type = "text/html; charset=utf-8"
        Response.set_header("Cache-Control", "no-cache" if public_cacheable else "no-store")
        Response.write(html)

    @staticmethod
    def write_json(obj: object, status_code: int = 200) -> None:
        Response.status_code = status_code
        Response.content_type = "application/json; charset=utf-8"
        Response.set_header("Cache-Control", "no-store")
        Response.write(json.dumps(obj, ensure_ascii=False))

    @staticmethod
    def write_success(message: str = "Success", data: object = None) -> None:
        payload = {"success": True, "message": message}
        if data is not None:
            payload["data"] = data
        ApiHelper.write_json(payload)

    @staticmethod
    def write_error(message: str, status_code: int = 400) -> None:
        ApiHelper.write_json({"success": False, "message": message}, status_code)
```

---

## HTML String Composition Rules

Work in two phases: **collect and encode** values first, then **compose** the HTML in one clean multiline f-string using single-quoted attributes:

```python
from pythonhttp import WebApp

# Phase 1: collect and encode values
title = WebApp.html_encode(book.title)
author = WebApp.html_encode(book.author)
status = "Sold out" if book.stock == 0 else ("Low stock" if book.stock < 5 else "In stock")

# Phase 2: compose in one readable block
parts.append(f"""
<div class='card-book' data-id='{book.id}'>
    <strong>{title}</strong><br>
    Author: {author}<br>
    Status: {status}<br>
    <button type='button' class='btn-edit'>Edit</button>
</div>""")
```

* **Encoding Rules**: HTML content -> `WebApp.html_encode(v)`, attributes -> `WebApp.html_attribute_encode(v)`, URLs -> `WebApp.url_encode(v)`, inside `<script>` -> `json.dumps(v)`.
* **Data Islands**: Pass dynamic values to JavaScript exclusively through `json.dumps(value)` (or guaranteed integers). Keep all event listeners and behavior in external `.js` files loaded via `StaticAsset.script()`.

---

## Cache-Busting (`static_asset.py`)

```python
import os
from datetime import datetime, timezone
from pythonhttp import WebApp

class StaticAsset:
    @staticmethod
    def script(path: str) -> str:
        return f"<script src='{path}?v={StaticAsset._version(path)}'></script>"

    @staticmethod
    def css(path: str) -> str:
        return f"<link rel='stylesheet' href='{path}?v={StaticAsset._version(path)}' />"

    @staticmethod
    def component(name: str) -> str:
        return f"{StaticAsset.css(f'/css/components/{name}.css')}\n{StaticAsset.script(f'/js/components/{name}.js')}"

    @staticmethod
    def _version(path: str) -> str:
        phys = WebApp.map_path(path)
        if phys and os.path.isfile(phys):
            dt = datetime.fromtimestamp(os.path.getmtime(phys), tz=timezone.utc)
            return dt.strftime("%Y%m%d%H%M%S")
        return "0"
```

---

## File Upload Safety Checklist (`Request.files`)

1. Store uploaded files **outside public static routes** (e.g., `WebApp.map_path("~/App_Data/uploads")`).
2. Whitelist allowed extensions before saving.
3. Generate stored filenames via `uuid.uuid4().hex + ext` (never trust `upload.file_name` as a disk path).
4. Enforce upload size caps via `WebApp.options.max_request_body_size` and per-file length checks.

```python
import os, uuid
from pythonhttp import Request, WebApp
from engine.api_helper import ApiHelper

upload = Request.files["file"]
if upload is None or upload.content_length == 0:
    ApiHelper.write_error("No file uploaded")
    return
ext = os.path.splitext(upload.file_name)[1].lower()
if ext not in (".png", ".jpg", ".pdf"):
    ApiHelper.write_error("File type not allowed")
    return

dest_dir = WebApp.map_path("~/App_Data/uploads")
os.makedirs(dest_dir, exist_ok=True)
upload.save_as(os.path.join(dest_dir, uuid.uuid4().hex + ext))
```

---

## HTTP Cache-Control Policy

| Response | `Cache-Control` | Paired with |
| :--- | :--- | :--- |
| Public-facing HTML pages | `no-cache` | `ETag` (hash of rendered HTML) -> `If-None-Match` answered with `304 Not Modified` |
| Versioned static files (`.css`, `.js` with `?v=...`) | `public, max-age=31536000, immutable` | Versioned URLs via `StaticAsset` (`?v=timestamp`) |
| Unversioned static files (`/favicon.ico`) | `public, no-cache` | Revalidates on change while allowing public caching |
| Admin pages, APIs, dynamic forms, 404s, redirects | `no-store` | (none) |

---

## HTTPS, Reverse Proxies & Background Work

* **Direct HTTPS (PEM + Auto-Reload)**:
  ```python
  WebApp.use_https("certs/fullchain.pem", "certs/privkey.pem", port=443)
  WebApp.run(80, on_request)
  ```
  Renewed certificates (Let's Encrypt) are reloaded automatically every `tls_reload_interval` (default 10 minutes) without restarting the process.
* **Behind Nginx / Reverse Proxy**:
  ```python
  WebApp.options.add_trusted_proxy("127.0.0.1")
  WebApp.options.add_trusted_proxy("::1")
  ```
* **Graceful Background Work**:
  ```python
  WebApp.background_work(lambda shutdown_event: do_export(task_id, shutdown_event))
  ```
  `HttpServer.stop()` signals `shutdown_event` and waits for running background tasks up to `shutdown_timeout`.
