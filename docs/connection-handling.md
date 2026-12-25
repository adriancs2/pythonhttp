# How pythonhttp Handles Connections

*...and how its hybrid asyncio + worker pool protects your web app from floods.*

[<- Back to README](../README.md)

---

## Contents

1. [The short version](#1-the-short-version)
2. [The cast: who does what](#2-the-cast-who-does-what)
3. [A day in the life of a connection](#3-a-day-in-the-life-of-a-connection)
4. [Measured: what the asyncio I/O layer buys you](#4-measured-what-the-asyncio-io-layer-buys-you)
5. [What the asyncio I/O layer does not do](#5-what-the-asyncio-io-layer-does-not-do)
6. [When requests flood in](#6-when-requests-flood-in)
7. [The workers are a dam (and how the Python GIL fits in)](#7-the-workers-are-a-dam-and-how-the-python-gil-fits-in)
8. [How a server collapses from the inside out](#8-how-a-server-collapses-from-the-inside-out)
9. [The fix: long work becomes a background job](#9-the-fix-long-work-becomes-a-background-job)
10. [Questions that come up](#10-questions-that-come-up)
11. [Tuning cheat sheet](#11-tuning-cheat-sheet)

---

## 1. The short version

* `pythonhttp` splits connection handling into **two distinct stages**:
  1. **One `asyncio` I/O thread (`pythonhttp-io`)** accepts connections, watches idle keep-alive sockets via OS-native I/O (`ProactorEventLoop` / IOCP on Windows, `epoll` on Linux, `kqueue` on macOS), parses HTTP/1.1 headers, and even reads/decodes full request bodies (including chunked uploads) without touching any worker thread.
  2. **A fixed `ThreadPoolExecutor` (`max_workers`, default `max(32, cpu_count * 8)`, e.g. 64 on an 8-thread CPU)** runs your synchronous Python handler (`on_request`) only after a complete request has arrived.
* So **idle keep-alive connections, silent clients, slowloris headers, and slow-trickling uploads hold 0 worker threads**.
* The `max_workers` pool also acts as a **dam**: no matter how many requests arrive, at most `max_workers` run inside your application at once. That protects your database, external APIs, and memory from being flooded.
* Because Python's GIL is released during blocking I/O (databases, HTTP calls, disk reads), `pythonhttp`'s worker threads handle concurrent I/O-bound web traffic very well. For CPU-heavy pure-Python code, however, adding more threads will not bypass the GIL: move heavy CPU work to separate processes (`ProcessPoolExecutor`) or run multiple `pythonhttp` processes behind Nginx.

---

## 2. The cast: who does what

```text
                     +--------------------------------------------------+
 browsers --connect->|  ASYNCIO EVENT LOOP   1 thread (pythonhttp-io),  |<---------+
                     |  (IOCP / epoll /      accepts sockets, enforces  |          |
                     |   kqueue)             max_connections, parses    |          |
                     |                       full head + body, timers   |          |
                     +------------------------+-------------------------+          |
                                              | complete request ready             | keep-alive:
                                              v                                    | returns to
                     +--------------------------------------------------+          | IDLE on the
                     |  WORKER POOL          runs your sync handler     |----------+ event loop
                     |  (ThreadPoolExecutor  with HttpContext.current,  |            (0 workers)
                     |   max_workers = 64)   streams response back to   |
                     |                       event loop w/ backpressure |
                     +--------------------------------------------------+
```

| Who | Threads | Job |
|---|---|---|
| **Asyncio I/O loop** (`src/pythonhttp/server/http_server.py`, `connection.py`) | 1 (`pythonhttp-io`) | Accepts TCP/TLS connections, enforces `max_connections`, runs each socket's `Connection(asyncio.Protocol)` state machine (`IDLE -> READING_HEAD -> READING_BODY -> DISPATCHING -> CLOSING`), parses headers (`HttpRequestParser`), decodes `Content-Length` / `ChunkedDecoder` bodies, enforces all read/idle timeouts, and writes response bytes to the OS socket. |
| **Worker pool** (`ThreadPoolExecutor`) | `max_workers` (default `max(32, cpu_count * 8)`) | Receives only **complete** `(head, body)` requests, resolves `X-Forwarded-*` for `trusted_proxies`, sets `HttpContext.current` (`ContextVar`), runs your synchronous handler, and flushes response bytes back to the event loop through `_AsyncResponseSink`. |
| **Your handler** | Runs on a worker thread | Plain synchronous Python: `def on_request(ctx)` or ambient `def on_request()`. |

In everyday terms: think of a government office with a smart front desk. The **front desk (`asyncio`)** lets visitors in, watches the waiting room, checks every form for completeness, and even collects all attachments while a slow visitor finishes filling things out. Only when a folder is 100% complete does the front desk hand it to the next free **clerk (a worker thread)**. The clerk processes it, hands the answer back to the front desk to deliver, and the visitor returns to the waiting room in case they have another request.

**Clerks never wait on the network to receive a request.** They only run your application code.

---

## 3. A day in the life of a connection

### Example 1: a visitor clicks around, then leaves

```text
time      what happens                                           who holds the connection
-------   ----------------------------------------------------   ------------------------
0.000 s   Browser connects. connection_made() registers socket,  asyncio event loop (IDLE)
          sets TCP_NODELAY, arms request_headers_timeout (30 s).
0.002 s   Browser sends "GET /products". data_received() parses  asyncio event loop
          head (no body) and submits to ThreadPoolExecutor.      (READING_HEAD -> DISPATCHING)
0.002 s   Worker #7 sets HttpContext.current, runs handler       worker #7
          (3 ms), calls response.complete() -> writes via sink.
0.005 s   _on_handler_complete() runs on event loop: resets to   asyncio event loop (IDLE)
          IDLE and arms keep_alive_timeout (60 s). Worker #7     (0 worker threads!)
          is immediately free.
          ... user reads page for 4 seconds ...                  asyncio event loop (IDLE)
4.005 s   User clicks "GET /products/42". Parsed on event loop,  worker #22 -> asyncio (IDLE)
          served by Worker #22 (4 ms), returned to IDLE.
          ... user closes tab without closing the socket ...     asyncio event loop (IDLE)
64.009 s  keep_alive_timeout (60 s) fires: socket closed.        closed
```

Worker threads held this connection for **7 ms out of 64 seconds**.

### Example 2: silent, slowloris, or slow-upload clients

* **Silent client:** Connects and sends nothing. Stays in `IDLE` on the event loop until `request_headers_timeout` (30 s) fires, then closes silently. **0 worker threads used.**
* **Slowloris headers:** Sends headers a few bytes at a time. `Connection` stays in `READING_HEAD` on the event loop, calling `HttpRequestParser.parse_head` on each arrival. If the full head does not arrive within `request_headers_timeout` (30 s), it replies `408 Request Timeout` and closes. **0 worker threads used.**
* **Slow body upload:** Sends a large `Content-Length` or `Transfer-Encoding: chunked` body slowly. `Connection` stays in `READING_BODY` on the event loop, checking `max_request_body_size` (30 MB -> `413`), `body_read_timeout` (30 s -> `408`), and `min_request_body_bytes_per_second` (240 B/s after 5 s grace -> `408`). Still **0 worker threads used** until the entire body arrives!
* **Slow response download (backpressure):** When a worker writes a large response, `_AsyncResponseSink` batches writes in 64 KB chunks and respects `asyncio`'s `pause_writing()` / `resume_writing()` via a `threading.Event` (`_write_ready`). If the client stops reading for longer than `send_timeout` (60 s), the connection is aborted so memory cannot balloon.
* **Pipelined bursts:** If a client sends more than 64 KB of follow-up data while its first request is still in `DISPATCHING`, `Connection` calls `transport.pause_reading()` and resumes reading only after the current request finishes.

---

## 4. Measured: what the asyncio I/O layer buys you

Measured on a 4-core / 8-thread Windows test machine (`Intel i7-4770S`, CPython `3.14.10` standard GIL build, `httpsuite` benchmark):

| Scenario | Throughput | Avg / p99 | Process Threads | Process RAM | Errors |
|---|---:|---:|---:|---:|---:|
| **Keep-Alive Throughput** (`GET /hello`, 32 conns) | 3,515 req/s | 9.87 ms / 46.00 ms | 22 | 25.5 MB | 0 |
| **Static File Serving** (`GET /static/site.css`, 32 conns) | 2,013 req/s | 17.30 ms / 85.79 ms | 23 | 28.4 MB | 0 |
| **Blocking / Slow Handler Burst** (`GET /slow?ms=15`, 128 clients) | 3,310 req/s | 50.18 ms / 451.19 ms | 70 | 41.2 MB | 0 |
| **Idle Keep-Alive Flood** (1,500 idle + 50 active on `/hello`) | 3,450 req/s | p99 172.85 ms | **7 (+0)** | 123.0 MB (+100.3) | 0 |

Key takeaways from the measurements:

1. **1,500 idle connections with +0 threads:** Holding 1,500 idle keep-alive sockets added **zero OS threads** (only 7 threads total in the process) and reduced active throughput by less than **2%** (`3,515` -> `3,450 req/s`), with 0 errors.
2. **Strong I/O-bound concurrency:** Under 128 concurrent clients waiting 15 ms per request (`Scenario 3`), `pythonhttp` achieved **3,310 req/s** (80% of `cshttp`'s 4,104 req/s and 84% of `nodehttp`'s 3,944 req/s) because blocking I/O in Python releases the GIL.
3. **Why p99 jumped in Scenario 3:** On the 8-logical-core test machine, default `max_workers` was `64` (`8 * 8`), so half of the 128 simultaneous clients queued behind the first 64. Raising `options.max_workers = 128` eliminates that queueing when the downstream database or API can handle 128 concurrent calls.

---

## 5. What the asyncio I/O layer does not do

The `asyncio` front end removes the cost of **waiting for the client** (idle sockets, slow headers, slow uploads). It cannot remove the cost of **your handler's real work**:

```text
requests completed per second  =  max_workers  /  seconds of work per request   (for I/O-bound work)

64 workers,  0.015 s I/O wait per request  ->  ~4,266 req/s theoretical ceiling
64 workers,  0.200 s I/O wait per request  ->     320 req/s
64 workers, 10.000 s I/O wait per request  ->     6.4 req/s
```

**Opening the front gate wider does not make slow work finish sooner.** Whatever takes 10 seconds still takes 10 seconds, whether the server has 64 workers or 64,000 open sockets. The front gate decides how many people can *wait*; your handler and downstream systems decide how fast they are *served*.

---

## 6. When requests flood in

Suppose a page takes 10 seconds to generate, and visitors request it 20 times per second while `max_workers = 64`:

```text
capacity:  64 workers / 10 s = 6.4 requests finished per second
arriving:  20 requests per second
backlog:   grows by 20 - 6.4 = 13.6 requests every second

after 10 s:     136 waiting      the newest waits ~21 s
after 60 s:     816 waiting      the newest waits ~2 minutes
```

Where that backlog collects matters:

| Design | Where the flood collects |
|---|---|
| `pythonhttp` | **In front of the worker pool** (the `ThreadPoolExecutor` queue). Your app keeps working steadily on `max_workers` requests at a time. |
| Unbounded async server | **Inside your app**: thousands of coroutines all in progress at once, all competing for the same database pool, external APIs, and memory. |

---

## 7. The workers are a dam (and how the Python GIL fits in)

The `max_workers` limit acts as a **dam** between the flood outside and the machinery inside:

### 7.1 Protecting databases and external APIs (I/O-bound work)

When your handler waits on SQLite, MySQL, PostgreSQL, Redis, disk I/O, or an external HTTP API, CPython **releases the GIL**. Multiple worker threads wait in parallel cleanly.

Even so, the system you are waiting **on** is not infinite:
* A database has a limited connection pool and query concurrency. If the database offers 100 connections, pushing 2,000 simultaneous queries through slows down every query and can impact other apps sharing that database.
* External APIs enforce rate limits (`429`) or charge per retry.

With `max_workers` as a dam, your app sends at most `max_workers` concurrent queries or API calls.

### 7.2 Protecting the CPU (and respecting the GIL)

In standard CPython, the **Global Interpreter Lock (GIL)** allows only **one** thread to execute pure-Python bytecode at a time.

* If your handler does heavy pure-Python CPU work (large loops, pure-Python parsing, report computation), **raising `max_workers` will not make it faster**, and too many CPU-bound threads fighting over the GIL can actually reduce throughput.
* Note that C-backed libraries (such as `zlib`, `hashlib`, Pillow, NumPy, or native DB drivers) often release the GIL during their C routines, so they do benefit from multiple threads.
* To scale pure-Python CPU work across multiple cores, either offload the heavy task to a `ProcessPoolExecutor` or run **multiple `pythonhttp` processes behind Nginx** (one process per core, or run on a free-threaded Python build).

---

## 8. How a server collapses from the inside out

When a server accepts more work than it can finish, failure spreads outward in a loop:

```text
   1. App is slow (CPU/GIL saturated, database slow, or external API slow)
        |
        v
   2. Requests take longer -> more pile up in the worker pool and queue
        |
        v
   3. Browser spins with no feedback -> users click Refresh; clients retry
        |
        v
   4. More requests arrive while the server still computes abandoned work
        |
        +-----> back to 1, worse every cycle (congestive collapse)
```

### `max_connections`: the spillway

When total open connections (idle + active) reach `max_connections` (default `10,000`), `HttpServer._register_connection` refuses additional connections immediately and closes the socket in `connection_made` before any buffer or worker is allocated.

### A full dam is a signal

If all `max_workers` threads stay busy, `pythonhttp` is telling you something inside your app is slow:

| Symptom | Where to look |
|---|---|
| 1 CPU core at 100%, all Python handlers sluggish | Heavy pure-Python CPU work holding the GIL: cache it, move it to `ProcessPoolExecutor`, or run multiple processes behind Nginx |
| CPU low, requests slow | Waiting on DB queries (missing indexes?), slow external API, or a Python `threading.Lock` |
| High p99 under 100+ concurrent I/O-bound clients | `max_workers` is smaller than your concurrent I/O load; raise `options.max_workers` if your DB/API can handle it |
| Only some routes slow | Profile that handler |

---

## 9. The fix: long work becomes a background job

**Rule of thumb:** If a task predictably takes longer than **5 to 10 seconds** (report generation, PDF building, bulk imports, slow external API pipelines), do not run it inside an HTTP request. Split it into three layers:

```text
 browser                    HTTP worker (microseconds)       background workers (e.g. 4)
 -------                    --------------------------       ---------------------------
 POST /report/start  -----> create job #17 in tracker
                            put #17 on bounded queue   ----> worker takes #17, runs the
 <-- 202 {"id":17}          returns immediately              10 s of real work
 connection free

 every 2 s:
 GET /report/status?id=17 -> read tracker #17                updates progress 30% -> 60%
 <-- {"progress":30}         returns in microseconds
```

A minimal bounded-queue pattern in Python:

```python
import queue
import threading
import uuid
from pythonhttp import Request, Response

JOB_QUEUE: queue.Queue[str] = queue.Queue(maxsize=100)  # bounded queue
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _worker_loop() -> None:
    while True:
        job_id = JOB_QUEUE.get()
        try:
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "running"
            # ... perform the 10 s work, updating JOBS[job_id]["progress"] ...
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "done"
                JOBS[job_id]["progress"] = 100
        except Exception as ex:
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "failed"
                JOBS[job_id]["result"] = str(ex)
        finally:
            JOB_QUEUE.task_done()


# Start a fixed pool (e.g. 4 background workers) once at startup:
for i in range(4):
    threading.Thread(target=_worker_loop, daemon=True, name=f"report-bg-{i}").start()


def start_report() -> None:
    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "queued", "progress": 0, "result": ""}
    try:
        JOB_QUEUE.put_nowait(job_id)
    except queue.Full:
        with JOBS_LOCK:
            JOBS.pop(job_id, None)
        Response.status_code = 503
        Response.set_header("Retry-After", "30")
        Response.write("Job queue is full, please try again later.")
        return
    Response.status_code = 202
    Response.content_type = "application/json"
    Response.write(f'{{"id":"{job_id}"}}')
```

### Note on `WebApp.background_work`

`pythonhttp` also provides `WebApp.background_work(fn)` (`HostingEnvironment.background_work`), which starts a daemon thread (`pythonhttp-bg`) and tracks it so `HttpServer.stop()` signals its `threading.Event` and waits for it during graceful shutdown (`shutdown_timeout`, default 30 s).

* Use `WebApp.background_work` for **occasional, low-volume** background tasks (sending a welcome email, writing an audit log).
* Because each call spawns a thread, **do not** call `WebApp.background_work` on an unbounded public endpoint under flood; use a **fixed-size** worker pool + bounded `queue.Queue` (as above) for I/O jobs, or a `ProcessPoolExecutor` for CPU-heavy jobs.

### Housekeeping

* Expire old completed jobs from an in-memory dictionary (e.g. after 10 minutes), or memory grows forever.
* Verify that the requesting user owns `job_id` on every status poll.
* Use a database table (such as SQLite or PostgreSQL) if jobs must survive server restarts or be shared across multiple processes.

---

## 10. Questions that come up

### "If my handler waits for an external API, does it hold a worker?"

Yes. While your handler waits for the API, it holds 1 of your `max_workers` threads (though it releases the GIL, so other threads continue running freely). Ten handlers waiting 3 seconds for an API hold 10 of your 64 workers.

That is usually what you want: the worker pool prevents a traffic spike from slamming the external API with thousands of simultaneous calls. If the external API can comfortably handle more concurrency, raise `options.max_workers`.

### "Do background jobs use up my HTTP workers?"

**No.** Background workers are separate threads (or processes) that you start at launch:

```text
1 asyncio I/O thread  +  64 HTTP workers  +  4 background workers
                          ^ short requests    ^ long jobs only
```

Starting a job (`202`) or polling its status takes microseconds of an HTTP worker's time, keeping all 64 HTTP workers free for normal traffic even when every background worker is busy.

### "Shouldn't I just use a fully async Python framework (ASGI / FastAPI / aiohttp) instead?"

Use a fully async framework if your app relies heavily on **Server-Sent Events (SSE), WebSockets, or hundreds/thousands of simultaneous long-lived streams** (chat, live dashboards). Each open SSE stream in `pythonhttp` holds one of the `ThreadPoolExecutor` worker threads until the stream closes, so an application built around thousands of concurrent SSE streams is a poor fit for `pythonhttp` and belongs on an async ASGI server.

For normal web requests (HTML pages, JSON APIs, database queries, form uploads) and slow multi-step tasks (where good UX already pushes you to return `202` and run the work in a background worker), `pythonhttp` gives you:
* Zero-thread idle keep-alive scalability from `asyncio` (1,500+ idle sockets with +0 threads),
* Plain synchronous Python handlers with zero `async`/`await` coloring or async-driver compatibility headaches, and
* A built-in concurrency dam (`max_workers`) by default.

### "How does graceful shutdown work?"

When `Ctrl+C` is pressed (or `server.stop()` is called):

1. All listening sockets stop accepting new connections, and the TLS certificate reload timer is cancelled.
2. Every connection currently in the `IDLE` state is closed immediately via `close_if_idle()`.
3. In-flight requests are given up to `shutdown_timeout` (default 30 s) to finish sending their responses; any remaining connections at the deadline are aborted.
4. The `asyncio` event loop and `ThreadPoolExecutor` shut down.
5. Any remaining time in `shutdown_timeout` is passed to `HostingEnvironment.initiate_shutdown(left)`, which signals the shutdown `threading.Event` and waits for tracked `WebApp.background_work` tasks to finish.

---

## 11. Tuning cheat sheet

| Situation | Recommendation |
|---|---|
| Normal website, fast handlers (< 100 ms) | Defaults (`max_workers = max(32, cpu_count * 8)`) are fine |
| Many idle keep-alive visitors (1,000+) | Defaults are fine: `asyncio` holds idle sockets with 0 worker threads |
| Handlers mostly *wait* on DB/APIs that have spare capacity (100+ concurrent clients) | Raise `options.max_workers` (e.g. `128` to `256`) |
| Handlers do heavy pure-Python *CPU* work | More threads will not bypass the GIL; use `ProcessPoolExecutor` or run multiple `pythonhttp` processes behind Nginx |
| Any task > 5 to 10 seconds | Background job (`202`) + status polling (section 9) |
| Behind Nginx / Caddy / IIS reverse proxy | Defaults are fine; add proxy IP via `options.add_trusted_proxy(...)` (`WebApp.run` auto-trusts loopback when `PORT` is set) |
| Cap total open sockets lower | Lower `options.max_connections` (default `10,000`) |
| Limit keep-alive reuse per socket | Set `options.max_requests_per_connection` (default `0`, unlimited) |
| Slowloris / slow-client hardening | Tune `request_headers_timeout` (30 s), `body_read_timeout` (30 s), `min_request_body_bytes_per_second` (240 B/s), `send_timeout` (60 s) |
| Thousands of concurrent SSE / WebSocket streams | Use a fully async ASGI server (or route `/events` to a dedicated async service) |

---

[<- Back to README](../README.md)
