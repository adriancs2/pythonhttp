"""Application physical root, MapPath with root-escape protection, and tracked background work."""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable

from .common import HttpException


class HostingEnvironment:
    """Manages application physical root, MapPath, and graceful background work tracking."""

    _lock = threading.Lock()
    _cond = threading.Condition(_lock)
    _root: str | None = None
    _shutdown_event = threading.Event()
    _pending = 0
    _shutting_down = False
    background_work_error: Callable[[Exception], None] | None = None

    @classmethod
    def get_application_physical_path(cls) -> str:
        r = cls._root
        if r is None:
            cls.set_application_physical_path(os.getcwd())
            r = cls._root
        assert r is not None
        return r

    @classmethod
    def set_application_physical_path(cls, path: str) -> None:
        if not path:
            raise ValueError("path is required")
        full = os.path.abspath(path)
        if not full.endswith(os.sep):
            full += os.sep
        cls._root = full

    @classmethod
    def begin_hosting(cls, physical_path: str | None = None) -> None:
        if physical_path:
            cls.set_application_physical_path(physical_path)
        with cls._lock:
            if cls._shutting_down:
                cls._shutting_down = False
                cls._shutdown_event = threading.Event()

    @classmethod
    def shutdown_initiated(cls) -> bool:
        with cls._lock:
            return cls._shutting_down

    @classmethod
    def shutdown_token(cls) -> threading.Event:
        with cls._lock:
            return cls._shutdown_event

    @classmethod
    def pending_background_work_items(cls) -> int:
        with cls._lock:
            return cls._pending

    @classmethod
    def map_path(cls, virtual_path: str | None) -> str:
        """
        Maps '~/x', '/x' or 'x' to a physical path under the application root.
        Raises HttpException(400) for physical paths (':'), control characters, '..' segments
        (even when the result would stay under the root), and segments ending with '.' or ' '.
        """
        root = cls.get_application_physical_path()
        root_no_sep = root.rstrip(os.sep)
        if not virtual_path or virtual_path in ("~", "~/", "/"):
            return root_no_sep
        if ":" in virtual_path:
            raise HttpException(400, f"'{virtual_path}' is a physical path, but a virtual path was expected.")
        v = virtual_path.replace("\\", "/")
        if v.startswith("~/"):
            v = v[2:]
        elif v.startswith("/"):
            v = v[1:]
        for ch in v:
            if ord(ch) < 0x20:
                raise HttpException(400, "The path contains control characters.")
        for seg in v.split("/"):
            if seg == "..":
                raise HttpException(400, "The path must not contain '..' segments.")
            if seg and seg != "." and (seg[-1] == "." or seg[-1] == " "):
                raise HttpException(400, "Path segments must not end with a dot or space.")
        rel = v.replace("/", os.sep)
        full = os.path.abspath(os.path.join(root_no_sep, rel))
        if os.name == "nt":
            full_cmp = full.lower()
            root_cmp = root.lower()
            root_no_sep_cmp = root_no_sep.lower()
        else:
            full_cmp = full
            root_cmp = root
            root_no_sep_cmp = root_no_sep
        if full_cmp != root_no_sep_cmp and not full_cmp.startswith(root_cmp):
            raise HttpException(400, "Cannot use a leading .. to exit above the top directory.")
        return full

    @classmethod
    def background_work(cls, work_item: Callable[[threading.Event], None]) -> None:
        """Queues a background work item tracked for graceful server shutdown."""
        if work_item is None:
            raise ValueError("work_item is required")
        with cls._lock:
            if cls._shutting_down:
                return
            token = cls._shutdown_event
            cls._pending += 1

        def _runner() -> None:
            try:
                work_item(token)
            except Exception as ex:
                cls._report(ex)
            finally:
                with cls._cond:
                    cls._pending -= 1
                    cls._cond.notify_all()

        t = threading.Thread(target=_runner, daemon=True, name="pythonhttp-bg")
        t.start()

    @classmethod
    def initiate_shutdown(cls, timeout: float = 30.0) -> bool:
        """Stops accepting work, signals shutdown_token, and waits for running items."""
        with cls._lock:
            cls._shutting_down = True
            ev = cls._shutdown_event
        ev.set()
        deadline = time.monotonic() + timeout
        with cls._cond:
            while cls._pending > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                cls._cond.wait(left)
            return cls._pending == 0

    @classmethod
    def _report(cls, ex: Exception) -> None:
        handler = cls.background_work_error
        if handler is not None:
            try:
                handler(ex)
            except Exception:
                pass
        else:
            try:
                print(f"[pythonhttp] Background work item failed: {ex}", file=sys.stderr)
            except Exception:
                pass
