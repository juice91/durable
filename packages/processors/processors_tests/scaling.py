"""Guard tests without a wall-clock cap, so a slow or loaded runner cannot fail them.

- `assert_scales_linearly`: the CPU time of one call on 32 times the text may be about 32 times as much (a quadratic
  scan costs about 1,000 times), whatever the runner's speed;
- `count_matches`: how many matches the engine pulls from each pattern, which is the number of searches it makes."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any

SMALL_CHARS = 4 * 1024
LARGE_CHARS = 128 * 1024
MAX_RATIO = 160  # five times what linear costs, a sixth of what quadratic costs
_ROUNDS = 5
_SAMPLE_SECONDS = 0.005


def _cpu_seconds_per_call(run: Callable[[str], object], text: str) -> float:
    # CPU time of this thread, so time the runner spends on other work is not counted. Short calls are repeated until
    # the sample is far above the clock's resolution.
    calls = 0
    started = time.thread_time()
    while True:
        run(text)
        calls += 1
        spent = time.thread_time() - started
        if spent >= _SAMPLE_SECONDS:
            return spent / calls


def assert_scales_linearly(run: Callable[[str], object], unit: str, tail: str = "") -> None:
    """`run` on `unit` repeated (then `tail`), at both sizes: interleaved, the best of each, so a slow spell (a busy or
    slower core) reaches both."""
    small, large = (
        (unit * (size // len(unit) + 1))[: size - len(tail)] + tail for size in (SMALL_CHARS, LARGE_CHARS)
    )
    rounds = [(_cpu_seconds_per_call(run, small), _cpu_seconds_per_call(run, large)) for _ in range(_ROUNDS)]
    best_small, best_large = (min(times) for times in zip(*rounds))
    assert best_large < MAX_RATIO * best_small, (unit, best_small, best_large)


class _Counted:
    def __init__(self, regexp: Any) -> None:
        self.regexp = regexp
        self.matches = 0

    def finditer(self, text: str) -> Iterator[Any]:
        for match in self.regexp.finditer(text):
            self.matches += 1
            yield match


def count_matches(chain: Sequence[Any]) -> list[_Counted]:
    """Wrap the patterns of a one-processor `regex_blocklist` chain; each wrapper's `matches` is filled by later runs."""
    (processor,) = chain
    counted = [_Counted(p) for p in processor.patterns]
    processor.patterns = tuple(counted)
    return counted
