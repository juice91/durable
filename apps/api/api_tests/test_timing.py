"""The guard itself: it passes work that grows with its input and catches work that grows with its square."""

from __future__ import annotations

import pytest

from .timing import assert_scales_linearly


def _linear(n: int) -> None:
    for _ in range(n):
        pass


def _quadratic(n: int) -> None:
    for _ in range(n):
        _linear(n)


def test_linear_work_passes_and_quadratic_work_fails() -> None:
    assert_scales_linearly(_linear, 20_000, 160_000, growth=8)
    with pytest.raises(AssertionError):
        assert_scales_linearly(_quadratic, 200, 1_600, growth=8)
