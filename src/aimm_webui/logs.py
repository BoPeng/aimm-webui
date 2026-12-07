"""The log of the web UI: a handler that keeps recent records and sends new ones to the browsers.

Each record becomes a plain dict (Rich markup and ANSI escapes removed, obvious secrets
masked), is kept in a ring buffer for pages that open later (``/api/logs``), and is put on
the queue of every open ``/ws/stream``. Records come from the engine's loop and from the
worker threads that run the plugins, so queues are filled through their loop
(``call_soon_threadsafe``).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Set

# a safety net against API keys printed while debugging, not a full redaction
_SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "sk-***REDACTED***"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer ***REDACTED***"),
    (
        re.compile(r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9._\-]{12,}['\"]?"),
        r"\1=***REDACTED***",
    ),
]
# Rich markup such as "[bold red]x[/bold red]", and ANSI escapes
_RICH_MARKUP = re.compile(r"\[/?[^\[\]]{1,40}\]")
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    """Text without Rich markup and ANSI escapes."""
    return _RICH_MARKUP.sub("", _ANSI_ESCAPE.sub("", text))


def clean(text: str) -> str:
    """Text for the browser: plain, and with obvious secrets masked."""
    text = plain(text)
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def tenant_of(logger_name: str) -> str | None:
    """The tenant a record is about: tenants log to ``aimm.<tenant>``."""
    parts = logger_name.split(".")
    return parts[1] if len(parts) > 1 and parts[0] == "aimm" else None


class LogBroadcastHandler(logging.Handler):
    """Keeps the last ``capacity`` records and sends each new one to the subscribers."""

    def __init__(self: "LogBroadcastHandler", capacity: int = 2000) -> None:
        super().__init__()
        self.capacity = capacity
        self._buffer: Deque[Dict[str, Any]] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        # each subscriber's queue, with the loop it is read in
        self._subscribers: Set[Any] = set()
        self._loops: Dict[int, asyncio.AbstractEventLoop] = {}
        self._ids = itertools.count(1)

    def subscribe(self: "LogBroadcastHandler", queue: "asyncio.Queue[Dict[str, Any]]") -> None:
        """Send new records to ``queue``, which is read in the running loop."""
        loop = asyncio.get_running_loop()
        with self._lock:
            self._subscribers.add(queue)
            self._loops[id(queue)] = loop

    def unsubscribe(self: "LogBroadcastHandler", queue: "asyncio.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            self._subscribers.discard(queue)
            self._loops.pop(id(queue), None)

    def snapshot(
        self: "LogBroadcastHandler",
        limit: int | None = None,
        min_level: int = 0,
        tenant: str | None = None,
    ) -> List[Dict[str, Any]]:
        """The kept records, oldest first: the last ``limit`` of those that match."""
        with self._lock:
            found = [
                r
                for r in self._buffer
                if r["levelno"] >= min_level and (tenant is None or r["tenant"] in (None, tenant))
            ]
        return found[-limit:] if limit is not None and limit >= 0 else found

    def _record(self: "LogBroadcastHandler", record: logging.LogRecord) -> Dict[str, Any]:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        payload: Dict[str, Any] = {
            "id": next(self._ids),
            "time": record.created,
            "iso_time": time.strftime("%H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "levelno": record.levelno,
            "logger": record.name,
            "tenant": tenant_of(record.name),
            "message": clean(message),
            "location": f"{record.module}:{record.lineno}",
        }
        if record.exc_info:
            payload["exc_text"] = clean(logging.Formatter().formatException(record.exc_info))
        return payload

    def emit(self: "LogBroadcastHandler", record: logging.LogRecord) -> None:
        try:
            payload = self._record(record)
        except Exception:
            self.handleError(record)
            return
        with self._lock:
            self._buffer.append(payload)
            subscribers = [(q, self._loops[id(q)]) for q in self._subscribers]
        for queue, loop in subscribers:
            try:
                loop.call_soon_threadsafe(_put, queue, payload)
            except RuntimeError:  # the loop is closed
                self.unsubscribe(queue)


def _put(queue: "asyncio.Queue[Dict[str, Any]]", payload: Dict[str, Any]) -> None:
    """Queue a record; a slow reader loses its oldest records, never blocks the log."""
    if queue.full():
        queue.get_nowait()
    queue.put_nowait(payload)
