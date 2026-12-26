# Python Web Architecture Reference for `pythonhttp`

## Overview & Core Principles

This reference defines the **Pageless Web Architecture** for building high-performance Python web applications on **`pythonhttp`** (Python 3.11+, zero third-party dependencies).

*   **Core Model**: Full HTML documents are rendered directly in Python using `list` buffers (`parts.append(...)` + `"".join(parts)`) and `Response.write`, dispatched from a central `on_request()` router in `app.py`.
*   **No Heavy Framework Layer**: No Jinja/Django templates, no ORM magic, no MVC controller boilerplate, and no WSGI/ASGI server setup required.
*   **Dual Hosting**: The same architecture runs as a standalone web server (`WebApp.run(8080, on_request)`), a Windows/Linux background service, or an embedded local server inside a desktop/utility app (`HttpServer(options).start(...)`).

### Architectural Constraints & Compensations
*   **Process-Local Session**: In-memory session state is lost on process restart --> `lsid` cookie rehydration restores logged-in users from the database automatically.
*   **Synchronous Request Handlers**: Handlers execute straight through on `ThreadPoolExecutor` worker threads while `asyncio` (IOCP on Windows, epoll/kqueue on Unix) holds idle keep-alive connections with zero worker threads. Keep request work short and offload long-running jobs to `WebApp.background_work(...)`.
*   **HTTP-Free Business Logic**: Keep database access and reusable business logic in plain repository/service modules with no `Request`/`Response` dependency so core logic can be tested directly outside HTTP.

---

## Entry Point, Static Files & Routing (`app.py`)

Every incoming request enters `on_request()`. Put **all** public static files (shared and per-module `css/`, `js/`, `images/`) inside a single `/assets/` folder so static routing is **one single `if` check** instead of scanning a list of folders on every dynamic request. Then restore user session state and route via `path`. Every feature uses **two routes**: a page handler (`/books`) and an API handler (`/bookapi`).

```python
from pythonhttp import Request, Response, StaticFiles, WebApp
from engine.app_session import AppSession
from rh import (
    book_detail_page,
    book_page,
    book_page_api,
    home_page,
    not_found_page,
    user_profile_page,
)


def on_request() -> None:
    path = Request.path.lower().strip().rstrip("/")
    if not path:
        path = "/"

    # 1. Block private/internal folders
    if path.startswith("/app_data") or path.startswith("/engine") or path.startswith("/rh") or path.startswith("/__pycache__"):
        not_found_page.handle_request()
        return

    # 2. Single static file branch: all public folders live under /assets/
    #    (safe_combine returns None if the path leaves the assets folder)
    if path.startswith("/assets/"):
        file_path = StaticFiles.safe_combine(WebApp.map_path("~/assets"), path[8:])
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
    if path == "/favicon.ico":
        Response.transmit_file(WebApp.map_path("~/assets/images/favicon.ico"))
        return

    # 5. Prefix routes for parameterized URLs (avoid query strings on page URLs)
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

> **Why one `/assets/` folder instead of multiple static prefixes?** Grouping `assets/css/`, `assets/js/`, `assets/images/`, and module folders like `assets/acc/js/` or `assets/hostel/css/` under one `/assets/` prefix means every dynamic request does **1 prefix check** instead of N, creates one clear security boundary (public inside `assets/`, private everywhere else), and maps to a single `location /assets/` rule in Nginx or a CDN.

> **Checking the start of the URL is not enough.** `Request.path` is already percent-decoded, so a request for `/assets/..%2fapp_data/config.json` arrives as `/assets/../app_data/config.json`: it passes the private-folder check and still starts with `/assets/`. Always resolve static files against their own folder with `StaticFiles.safe_combine()` (or serve them with `StaticFiles.try_serve()`), never against the application root. `transmit_file()` sends whatever physical path it is given and does no containment check of its own.

---

## Custom Session State (`AppSession`)

*   **Architecture Model**: `ssid` cookie -> in-process lock-guarded `dict[str, StateObject]` (RAM) -> persistent `login_sessions` DB record referenced by the `lsid` cookie.
*   **Fast Path**: Normal requests resolve the random hex `ssid` cookie directly against the in-memory `dict`.
*   **Persistent Login Recovery**: RAM state is cleared when the process restarts. A logged-in user presenting a valid `lsid` cookie is rehydrated from the DB-backed `login_sessions` table (storing a SHA-256 hash of the token) by `AppSession.try_restore_from_cookie()` at the start of `on_request()`. Anonymous RAM-only state is not durable.
*   **Cookie Flags**: Use `pythonhttp.HttpCookie` with `http_only=True`, `secure=Request.is_secure_connection`, and `same_site=SameSiteMode.LAX`.
*   **Lifecycle**: Issue a new `ssid` on login. Roll expiry forward only when remaining lifetime is less than 1/12 of the window.
*   **Facade Access**:
    ```python
    if not AppSession.is_logged_in():
        Response.redirect("/login")
        return
    me = AppSession.login_user()
    ```

---

## Class Conventions & File Structure

*   **One Handler Per File**: Maintain exactly 1 request handler per `.py` file inside `/rh/`.
*   **Data Model Convention**: Models use `snake_case` fields matching DB columns and class names prefixed with `ob` (e.g., `obBook`) or plain `@dataclass` models.

```text
/app.py                       <-- Entry point, static files & routing
/pythonhttp/                  <-- Zero-dependency HTTP/1.1 engine (copied or installed)
/engine/
    config.py                 <-- Connection string & app settings
    api_helper.py             <-- Shared JSON/HTML response & Cache-Control helpers
    guard.py                  <-- Auth / ownership guards
    static_asset.py           <-- Cache-busting asset tag generator
    page_template.py          <-- Master HTML shell
    app_session.py            <-- ssid/lsid session store
    models/
        ob_book.py            <-- Data Model
/rh/
    home_page.py              <-- Page Handlers
    book_page.py
    book_page_api.py          <-- API Handlers
    not_found_page.py
/assets/                      <-- Single public static root (1 if-check in on_request)
    css/    (site.css, books.css, components/book-picker.css)
    js/     (site.js, books.js, components/book-picker.js)
    images/ (favicon.ico, logo.png)
    acc/    (optional per-module subfolders: css/, js/, images/)
/App_Data/uploads/            <-- Private uploaded files (never served directly)
```

---

## API & JSON Standards

*   **Engine**: Python standard library `json` (`json.dumps`). Match DB columns (`snake_case`) or model properties consistently. **Never mix `camelCase`**.
*   **Response Structure**: `{ "success": true, "message": "Success", "data": {}, "items": [] }`

### `ApiHelper` Utility Class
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
        if data is None:
            ApiHelper.write_json({"success": True, "message": message})
        else:
            ApiHelper.write_json({"success": True, "message": message, "data": data})

    @staticmethod
    def write_error(message: str, status_code: int = 400) -> None:
        ApiHelper.write_json({"success": False, "message": message}, status_code)
```
> `pythonhttp` sends the buffered response cleanly when the handler returns. There is no `complete_request()` boilerplate needed after writing a response.

---

## HTML String Composition Rules

Compose HTML as multiline f-strings (`f"""..."""`) using **single-quoted attributes** (`'`). Avoid long chains of one-line `parts.append(...)` calls built with escaped quotes and `+` concatenation; they hide the HTML shape and make encoding mistakes easy to miss.

```python
# Avoid: HTML shape hidden, logic tangled into markup
parts.append("<div class='card-book' data-id='" + str(book.id) + "'>")
parts.append("<strong>" + WebApp.html_encode(book.title) + "</strong><br>")
parts.append("Status: " + ("Sold out" if book.stock == 0 else ("Low stock" if book.stock < 5 else "In stock")))
parts.append("</div>")
```

Work in two phases: **collect** values first (run logic, encode), then **compose** the HTML in one interpolated block.

```python
# Approved pattern - phase 1: collect and encode values
title = WebApp.html_encode(book.title)
author = WebApp.html_encode(book.author)
status = (
    "Sold out" if book.stock == 0
    else "Low stock" if book.stock < 5
    else "In stock"
)

# Approved pattern - phase 2: compose in one go
parts.append(f"""
<div class='card-book' data-id='{book.id}'>
    <strong>{title}</strong><br>
    Author: {author}<br>
    Status: {status}<br>
    <button type='button' class='btn-edit'>Edit</button>
</div>""")
```

*   **Default**: Write the whole fragment in a single multiline `parts.append(f"""...""")`.
*   **When to split**: Use several `parts.append(f"""...""")` blocks only when block-level control flow is needed (`if`/`else`, `match`, or a loop emitting repeated items). Each block should still be a readable multiline fragment.
*   **Approved String Forms**:
    1. `f"""..."""`: Default for multiline with dynamic values (leading newline after `f"""`).
    2. `"""..."""`: Static multiline HTML or blocks containing inline CSS/JS object literals (no `f`, so `{` and `}` need no doubling).
    3. `f"..."`: Single-line tag emitted conditionally.
*   **Encoding Rules**: HTML content -> `WebApp.html_encode(v)`, attributes -> `WebApp.html_attribute_encode(v)`, URLs -> `WebApp.url_encode(v)`, inside `<script>` -> `json.dumps(v)`.
*   **Button Type Rule**: Any `<button>` whose purpose is to fire JavaScript must explicitly declare `type='button'`. Use `type='submit'` only when native form submission is intentionally required.
*   **Accessibility & Separation**: Use semantic HTML and `aria-labelledby` or `aria-label`. Never interpolate raw user markup. Prefer `data-` attributes and delegated JS listeners over inline `onclick`.

---

## PageTemplate (Master Shell) & StaticAsset

### PageTemplate Surface
*   Set `title`, `description`, favicon, OG metadata, head tags, CSS links, navbar, container wrappers, script tags, and `body_class` (e.g., `page-books`).
*   Inject page-specific assets via `extra_header_text` and `extra_footer_text`.

```python
from engine.api_helper import ApiHelper
from engine.page_template import PageTemplate
from engine.static_asset import StaticAsset


def handle_request() -> None:
    pt = PageTemplate(
        title="Home",
        description="Welcome",
        body_class="page-home",
        extra_header_text=StaticAsset.css("/assets/css/home.css"),
        extra_footer_text=StaticAsset.script("/assets/js/home.js"),
    )

    parts = [
        pt.generate_html_header(),
        """
<section class='content'>
    <h1>Welcome</h1>
</section>""",
        pt.generate_html_footer(),
    ]

    ApiHelper.write_html("".join(parts))
```

### Cache-Busting (`StaticAsset`)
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
        return f"{StaticAsset.css(f'/assets/css/components/{name}.css')}\n{StaticAsset.script(f'/assets/js/components/{name}.js')}"

    @staticmethod
    def _version(path: str) -> str:
        phys = WebApp.map_path(path)
        if phys and os.path.isfile(phys):
            dt = datetime.fromtimestamp(os.path.getmtime(phys), tz=timezone.utc)
            return dt.strftime("%Y%m%d%H%M%S")
        return "0"
```

*   **Use `StaticAsset` for every CSS/JS reference**, including shared `site.css` / `site.js`, page files, and component files.
*   **Do not memoize `_version()`** into a static dictionary. Reading the file's write timestamp per request is an inexpensive metadata lookup and ensures edits to `.css`/`.js` files bust browser caches immediately without restarting the `pythonhttp` process.

---

## JavaScript Organization Rules

1. **Data Island Only Inline**: Python emits dynamic server data into inline `<script>` globals. **All Python -> JavaScript values must cross the boundary through `json.dumps(value)`**, except values already guaranteed to be numeric (such as a parsed `int`). Never hand-build JavaScript string literals such as `const title = '{book.title}';`. No inline functions or business logic.

   ```python
   # Note: for untrusted strings inside <script>, escape '</' as '<\/' or use WebApp.javascript_string_encode
   const_title = json.dumps(book.title).replace("</", "<\\/")
   const_books = json.dumps(lst_book).replace("</", "<\\/")
   ```

   ```html
   <script>
   const title = {const_title};
   const books = {const_books};
   const member_id = {member.id}; // safe only because this is an int
   </script>
   ```

2. **Static Behavior in External Files**: All logic and event listeners live in external `.js` files loaded via `StaticAsset.script()`.
3. **File Scoping**:
   * `/assets/js/site.js`: App-wide logic (must guard element lookups: `if (!el) return`).
   * `/assets/js/<page>.js`: Page-specific logic.
   * `/assets/js/components/<name>.js`: Reusable widgets (IIFE exposing constructor on `window`, receives data via `options`, DOM queries scoped to mount point, implements `destroy()`).
4. **Execution Timing**: Data islands precede script tags. Defer DOM execution to `document.addEventListener('DOMContentLoaded', ...)` inside the external file.
5. **Print-Document Exception**: Routes whose primary output is a printable HTML document should be server-rendered as final static HTML and contain **no JavaScript at all**, avoiding timing/race issues in browser or headless Chromium printing.

---

## CSS Organization Rules

1. **App-wide (`/assets/css/site.css`)**: Shared layout, reset, colors, navbar/footer.
2. **Page-specific (`/assets/css/<page>.css`)**: Scoped under `body_class` (e.g., `.page-books .card { ... }`).
3. **Component (`/assets/css/components/<name>.css`)**: Scoped by component prefix (e.g., `.bookpicker-item`).
4. **Dynamic Styles**: Emit dynamic CSS values as custom properties in inline data islands (`<style>:root { --brand: #E0F3EF; }</style>`); keep rules in `.css` files.
5. **Print-Document Exception**: For print/PDF-oriented HTML documents, prefer a **self-contained `<style>...</style>` block inside `<head>`** rather than external CSS fetches, making headless rendering deterministic. Keep normal interactive pages on versioned external CSS via `StaticAsset.css()`.

---

## Frontend Communication Patterns

### API Wrapper (`apiPost`) & Mutating Calls
```javascript
// site.js - Returns parsed JSON response object directly
async function apiPost(url, formData) {
    var res = await fetch(url, { method: 'POST', body: formData });
    if (!res.ok && res.status !== 400) throw new Error('Server error ' + res.status);
    return await res.json();
}

async function saveBook() {
    var fd = new FormData();
    fd.append('action', 'save-book');
    fd.append('id', document.getElementById('book-id').value);
    fd.append('title', document.getElementById('book-title').value);

    var data = await apiPost('/bookapi', fd);

    // Core Response Pattern: always branch on data.success
    if (data.success) {
        alert(data.message);
    } else {
        alert('Validation error: ' + data.message);
    }
}
```

### Pre-rendered HTML Fragment Consumption (`apiPostText`)
```javascript
// site.js - Helper for pre-rendered HTML fragment endpoints
async function apiPostText(url, formData) {
    var res = await fetch(url, { method: 'POST', body: formData });
    if (!res.ok && res.status !== 400) throw new Error('Server error ' + res.status);
    return await res.text();
}

async function getAllBooksHtml() {
    var fd = new FormData();
    fd.append('action', 'get-books-html');
    var html = await apiPostText('/bookapi', fd);
    document.getElementById('div-my-books').innerHTML = html;
}
```

---

## Backend API Patterns

### Request Action Dispatcher (`rh/book_page_api.py`)
```python
from pythonhttp import Request
from engine.api_helper import ApiHelper
from engine.guard import Guard, GuardException
from engine import log


def handle_request() -> None:
    action = (Request.form["action"] or Request.query_string["action"] or "").lower().strip()
    try:
        if action == "get-books-json":
            get_books_json()
        elif action == "get-books-html":
            get_books_html()
        elif action == "save-book":
            Guard.mutating()
            save_book()
        elif action == "delete-book":
            Guard.mutating()
            delete_book()
        else:
            ApiHelper.write_error(f"Unknown action: {action}", 400)
    except GuardException as gx:
        ApiHelper.write_error(gx.message, gx.status_code)
    except Exception as ex:
        log.error(ex)
        ApiHelper.write_error("An error occurred", 500)
```

### Data Access & Ownership Scoping Rules
*   **Row Ownership**: Scope entity operations by `user_id` directly in SQL (`WHERE id = %s AND user_id = %s`) or verify ownership before mutating. Return `404` on ownership failure.
*   **Unified Save Action**: `book_id <= 0` -> Insert; otherwise Update.
*   **Thin Handlers / HTTP-Free Core**: Handlers only read `Request` values and session context, invoke plain repository/service classes, and write the `Response`. Core modules must have no `pythonhttp` dependency so they can be unit-tested or scripted directly.

```python
def save_book() -> None:
    raw_id = (Request.form["id"] or "").strip()
    book_id = int(raw_id) if raw_id.lstrip("-").isdigit() else 0
    title = (Request.form["title"] or "").strip()
    if not title:
        ApiHelper.write_error("Title is required")
        return

    user_id = AppSession.login_user().id
    if book_id > 0 and not BookRepo.is_owned_by(book_id, user_id):
        ApiHelper.write_error("Not found", 404)
        return

    if book_id <= 0:
        BookRepo.insert(user_id, title)
        ApiHelper.write_success("Book added")
    else:
        BookRepo.update(book_id, title)
        ApiHelper.write_success("Book updated")
```

---

## Security Baseline

### `Guard` Framework
```python
class GuardException(Exception):
    def __init__(self, message: str, status_code: int = 403) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class Guard:
    @staticmethod
    def logged_in() -> None:
        if not AppSession.is_logged_in():
            raise GuardException("Not signed in", 401)

    @staticmethod
    def mutating() -> None:
        Guard.logged_in()
```

### File Upload Safety Checklist (`Request.files`)
1. Store uploaded files **outside public static routes** (e.g., `WebApp.map_path("~/App_Data/uploads")`).
2. Whitelist allowed file extensions before saving.
3. Generate stored filenames via `uuid.uuid4().hex` + extension (never trust `upload.file_name` as a disk path).
4. Enforce upload size limits via `WebApp.options.max_request_body_size` and per-file length checks in Python.

```python
import os
import uuid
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
stored_name = uuid.uuid4().hex + ext
upload.save_as(os.path.join(dest_dir, stored_name))
```

---

## HTTP Cache-Control Policy

Apply one consistent policy centrally through `ApiHelper` and the static file branch in `app.py`:

| Response | `Cache-Control` | Paired with |
| :--- | :--- | :--- |
| Public-facing HTML pages | `no-cache` | `ETag` (hash of rendered HTML) -> `If-None-Match` answered with `304 Not Modified` |
| Versioned static files (`.css`, `.js` with `?v=...`) and images | `public, max-age=31536000, immutable` | Versioned URLs via `StaticAsset` (`?v=timestamp`) |
| Unversioned static files (e.g., `/favicon.ico`, direct images) | `public, no-cache` | Revalidates on change while allowing public caching |
| Admin pages, APIs, dynamic forms, 404s, redirects | `no-store` | (none) |

```python
import hashlib
from pythonhttp import Request, Response


def send_public_html(html: str) -> None:
    etag = '"' + hashlib.sha1(html.encode("utf-8")).hexdigest()[:24] + '"'
    Response.set_header("ETag", etag)
    Response.set_header("Cache-Control", "no-cache")

    inm = Request.headers["If-None-Match"] or ""
    if etag in inm:
        Response.status_code = 304
        return

    Response.content_type = "text/html; charset=utf-8"
    Response.write(html)
```

---

## Background Tasks & State Tracking

### Graceful Background Work (`WebApp.background_work`)
Use `pythonhttp`'s built-in `WebApp.background_work` for long-running jobs. The server tracks active background tasks, signals the `shutdown_event` (`threading.Event`) on stop, and waits for them during graceful shutdown:

```python
WebApp.background_work(lambda shutdown_event: do_work(task_id, shutdown_event))
```

### Task State Tracking
*   Track progress in a lock-guarded `dict[int, TaskInfo]` keyed by task ID.
*   Authorize status polling endpoints by `owner_user_id`.
*   Polling clients should handle missing task IDs gracefully after a server restart.

---

## Request Lifecycle Diagram

```text
HTTP Request (pythonhttp asyncio IOCP/epoll Listener)
  │
  ▼
on_request() (app.py, running on ThreadPoolExecutor worker)
  │
  ├──► Block private folders (/app_data, /engine, /rh -> 404)
  │
  ├──► Static files (single check: /assets/ -> StaticFiles.safe_combine -> Response.transmit_file + Cache-Control: public, immutable if ?v= else public, no-cache)
  │
  ├──► AppSession.try_restore_from_cookie() (ssid -> RAM; lsid -> DB rehydrate)
  │
  ├──► Route Dispatch -> prefix-route fallthrough (dispatches to /rh/ Handler)
  │      │
  │      ▼
  │    [API handler] Guard.mutating() -> validate -> authorize row -> repo call -> ApiHelper.write_json()
  │      │
  │      ▼
  │    [Page handler] PageTemplate.generate_html_header() + list HTML body + generate_html_footer()
  │      │
  │      ▼
  │    ApiHelper.write_html() (sets Content-Type, Cache-Control, Response.write)
  │
  ▼
Handler returns -> pythonhttp flushes HTTP/1.1 Response to Client
```

---

## Python Performance Constraints

*   **Use `list.append` + `"".join(parts)` for HTML**: Never concatenate strings with `+=` inside loops. Building a `list[str]` and joining once avoids quadratic copying.
*   **Keep Handlers Short & I/O-Bound**: Standard CPython has a GIL (one thread executes Python bytecode at a time per process), while blocking I/O (SQLite, MySQL, Postgres, disk reads, outbound HTTP) releases the GIL. Offload CPU-heavy work (exports, PDF generation, batch jobs) to `WebApp.background_work(...)` or a worker process.
*   **Tune `max_workers` for Blocking Database Loads**: `ServerOptions.max_workers` defaults to `max(32, cpu_count * 8)` (64 on an 8-thread CPU). For apps expecting more than 64 concurrent blocking DB queries, raise `WebApp.options.max_workers = 128` (or higher).
*   **Avoid Unnecessary Per-Request Regexes & Heavy Imports**: Pre-compile any `re.compile(...)` patterns at module level and keep imports at the top of modules rather than inside request handlers.
