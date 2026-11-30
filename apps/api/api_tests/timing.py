"""Load-tolerant timing for guard tests: CPU time, best of three, cap scaled by EAP_TEST_TIME_FACTOR."""

from __future__ import annotations

import gc
import os
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")

# Raised on a loaded or slower runner (CI Heavy sets 2.0); 1.0 elsewhere.
TIME_FACTOR = float(os.environ.get("EAP_TEST_TIME_FACTOR", "1.0"))


def cap(seconds: float) -> float:
    return seconds * TIME_FACTOR


def best_of_3(fn: Callable[[], T]) -> tuple[T, float]:
    """Run fn three times; return the last result and the smallest CPU time (process_time).

    A real quadratic blow-up is slow in all three runs; a noisy neighbour is not.
    """
    best = float("inf")
    result: T
    for _ in range(3):
        start = time.process_time()
        result = fn()
        best = min(best, time.process_time() - start)
    return result, best


# `assert_scales_linearly`: how far above the growth of the input the CPU time may be (a quadratic scan on 8 times the
# input costs 64 times as much).
_HEADROOM = 3
_ROUNDS = 5
_SAMPLE_SECONDS = 0.02


def _cpu_seconds_per_call(run: Callable[[T], object], value: T) -> float:
    # CPU time of this thread, so neither other processes nor the session's background threads are counted. Short calls
    # are repeated until the sample is far above the clock's resolution. The garbage collector is off, as its passes
    # depend on what the rest of the session left on the heap.
    gc.collect()
    enabled = gc.isenabled()
    gc.disable()
    try:
        calls = 0
        started = time.thread_time()
        while True:
            run(value)
            calls += 1
            spent = time.thread_time() - started
            if spent >= _SAMPLE_SECONDS:
                return spent / calls
    finally:
        if enabled:
            gc.enable()


def assert_scales_linearly(run: Callable[[T], object], small: T, large: T, *, growth: int) -> None:
    """A guard without a time cap, so a slow or loaded runner cannot fail it: `run` on `large`, which is `growth` times
    `small`, takes at most about that many times the CPU time. Interleaved, the best of each, so a slow spell reaches
    both. (As processors_tests/scaling.py.)"""
    rounds = [(_cpu_seconds_per_call(run, small), _cpu_seconds_per_call(run, large)) for _ in range(_ROUNDS)]
    best_small, best_large = (min(times) for times in zip(*rounds))
    assert best_large < _HEADROOM * growth * best_small, (growth, best_small, best_large)
