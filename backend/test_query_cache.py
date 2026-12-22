import threading
import time

from app import query_cache
from app.query_cache import cached


def test_equal_requests_are_computed_once_even_at_the_same_time():
    query_cache.clear()
    calls = []

    @cached
    def slow(x):
        calls.append(x)
        time.sleep(0.05)
        return {"ok": True, "x": x}

    results = []
    threads = [threading.Thread(target=lambda: results.append(slow(1))) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert calls == [1] and len(results) == 20
    assert slow(2)["x"] == 2


def test_errors_and_cleared_data_are_not_kept():
    query_cache.clear()
    calls = []

    @cached
    def answer(ok):
        calls.append(ok)
        return {"ok": ok}

    answer(False), answer(False)
    answer(True), answer(True)
    assert calls == [False, False, True]
    query_cache.clear()
    answer(True)
    assert calls[-1] is True and len(calls) == 4
