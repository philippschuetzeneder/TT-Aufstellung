"""Remembers answers between data updates.

The data changes once a week, and the weekly run restarts the app. Equal requests that
arrive together are computed once; the others wait for that result.
"""

from __future__ import annotations

import functools
import threading
import time
from collections import OrderedDict

TTL_SECONDS = 3600.0
MAX_ENTRIES = 2000

_LOCK = threading.Lock()
_ENTRIES: OrderedDict[tuple, tuple[float, object]] = OrderedDict()
_RUNNING: dict[tuple, threading.Lock] = {}
_generation = 0


def clear() -> None:
    global _generation
    with _LOCK:
        _ENTRIES.clear()
        _generation += 1


def _lookup(key):
    entry = _ENTRIES.get(key)
    if entry is None or time.monotonic() - entry[0] > TTL_SECONDS:
        return None
    _ENTRIES.move_to_end(key)
    return entry


def cached(func):
    """For functions with hashable arguments whose results are not modified by callers."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        key = (func.__module__, func.__qualname__, args, tuple(sorted(kwargs.items())))
        with _LOCK:
            entry = _lookup(key)
            if entry is not None:
                return entry[1]
            running = _RUNNING.setdefault(key, threading.Lock())
        with running:
            with _LOCK:
                entry = _lookup(key)
                if entry is not None:
                    return entry[1]
                generation = _generation
            try:
                value = func(*args, **kwargs)
            finally:
                with _LOCK:
                    _RUNNING.pop(key, None)
            # An error answer must not stick, nor data read before a refresh.
            if not (isinstance(value, dict) and value.get('ok') is False):
                with _LOCK:
                    if generation == _generation:
                        _ENTRIES[key] = (time.monotonic(), value)
                        while len(_ENTRIES) > MAX_ENTRIES:
                            _ENTRIES.popitem(last=False)
            return value

    return wrapper
