"""Positive controls for interleavers supplied to Profiles B and E."""

from collections.abc import Callable
from typing import Any, TypeAlias, TypeVar

Interleaver: TypeAlias = Callable[[Callable[[], Any], Callable[[], Any]], tuple[Any, Any]]
_T = TypeVar("_T")
_U = TypeVar("_U")


def _record_result(operation: Callable[[], _T], results: list[_T]) -> Callable[[], _T]:
    def run() -> _T:
        result = operation()
        results.append(result)
        return result

    return run


def checked_interleave(
    schedule: Interleaver,
    first: Callable[[], _T],
    second: Callable[[], _U],
    *,
    label: str,
    operations: tuple[str, str],
) -> tuple[_T, _U]:
    """Judge the results of both real calls, even if an adapter returns a fabricated pair."""
    first_results: list[_T] = []
    second_results: list[_U] = []
    schedule(_record_result(first, first_results), _record_result(second, second_results))
    for count, name in zip((len(first_results), len(second_results)), operations, strict=True):
        assert count, f"{label} returned without running {name} to completion"
        assert count == 1, f"{label} ran {name} {count} times, expected one invocation"
    return first_results[0], second_results[0]
