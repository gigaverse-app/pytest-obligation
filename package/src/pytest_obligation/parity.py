"""
Fast-path and extension-hook parity: an optimization must preserve both state and overridable hooks.

Fusing queries or replacing an ORM loop with a single-statement CTE can pass
happy-path tests while silently dropping a subtle state transition or bypassing
an overridable subclass hook, signal, or rejection handler.

:class:`FastPathParity` runs both the reference path and the fast path from
fresh arrangements, checks positive controls (the reference path actually
changes the observation and exercises every declared hook), and asserts that
the fast path reaches the exact same observable state and invokes every
declared extension hook the same number of times.
"""

import functools
import inspect
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from typing import Any, Generic, TypeVar

from pytest_obligation.crash_histories import ExternalCall, _install, _same_seam
from pytest_obligation.helpers import Binding, entered_binding
from pytest_obligation.models import HarnessModel, ObligationContractDesignError

HandleT = TypeVar("HandleT")
ObservationT = TypeVar("ObservationT")


class FastPathParity(HarnessModel, Generic[HandleT, ObservationT]):
    """Describe a reference path and an optimized fast path that must remain behaviorally identical."""

    name: str
    #: Build fresh state before each run (factory or context manager yielding a handle).
    arrange: Binding[HandleT]
    #: The baseline / unoptimized production path.
    reference: Callable[[HandleT], object]
    #: The fused / optimized production path under test.
    fast_path: Callable[[HandleT], object]
    #: Comparable snapshot of durable and external state reachable from the handle.
    observe: Callable[[HandleT], ObservationT]
    #: Named extension hooks or callbacks whose invocation counts must match between paths.
    hooks: Mapping[str, ExternalCall] = {}
    #: Positive control: require the reference path to change ``observe(handle)``.
    require_state_change: bool = True
    #: Positive control: require the reference path to call every declared hook at least once.
    require_hook_calls: bool = True

    def model_post_init(self, _context: Any) -> None:
        if any(not name.strip() for name in self.hooks):
            raise ObligationContractDesignError(f"{self.name}: FastPathParity hook names must be non-blank")
        seen: list[tuple[str, ExternalCall]] = []
        for hook_name, seam in self.hooks.items():
            for earlier_name, earlier_seam in seen:
                if _same_seam(seam, earlier_seam):
                    raise ObligationContractDesignError(
                        f"{self.name}: hooks {earlier_name!r} and {hook_name!r} wrap the same seam {seam}; "
                        f"declare each seam once"
                    )
            seen.append((hook_name, seam))


def _counting_seam(seam: ExternalCall, on_call: Callable[[], None]) -> object:
    original = getattr(seam.owner, seam.attribute)
    descriptor = inspect.getattr_static(seam.owner, seam.attribute)

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                on_call()
                return await fn(*args, **kwargs)

            return async_wrapper

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            on_call()
            return fn(*args, **kwargs)

        return sync_wrapper

    if isinstance(seam.owner, type) and isinstance(descriptor, staticmethod):
        return staticmethod(wrap(original))
    if isinstance(seam.owner, type) and isinstance(descriptor, classmethod):
        return classmethod(wrap(descriptor.__func__))
    return wrap(original)


def _run_path(
    parity: FastPathParity[Any, Any],
    path: Callable[[Any], object],
) -> tuple[Any, Any, dict[str, int]]:
    counts: dict[str, int] = {name: 0 for name in parity.hooks}

    def bump(hook_name: str) -> Callable[[], None]:
        def record() -> None:
            counts[hook_name] += 1

        return record

    with entered_binding(parity.arrange) as handle:
        before = parity.observe(handle)
        with ExitStack() as stack:
            for hook_name, seam in parity.hooks.items():
                stack.callback(_install(seam.owner, seam.attribute, _counting_seam(seam, bump(hook_name))))
            path(handle)
        after = parity.observe(handle)
    return before, after, counts


def assert_fast_path_parity(parity: FastPathParity[Any, Any]) -> None:
    """
    Assert ``fast_path`` reaches ``reference``'s exact observable state and hook call counts.

    Fails positive controls when ``reference`` leaves the observation unchanged
    (unless ``require_state_change=False``) or never calls a declared hook
    (unless ``require_hook_calls=False``), so agreement between two no-ops or
    unreached hooks can never pass vacuously.
    """
    ref_before, ref_after, ref_counts = _run_path(parity, parity.reference)
    if parity.require_state_change:
        assert ref_after != ref_before, (
            f"{parity.name}: positive control failed: reference path left the observation unchanged "
            f"({ref_before!r}), so fast-path agreement would prove nothing"
        )
    if parity.require_hook_calls and parity.hooks:
        uncalled = sorted(name for name, count in ref_counts.items() if count == 0)
        assert not uncalled, (
            f"{parity.name}: positive control failed: reference path never called declared hook(s) "
            f"{uncalled}; parity on uncalled hooks would pass vacuously"
        )

    _fast_before, fast_after, fast_counts = _run_path(parity, parity.fast_path)
    assert fast_after == ref_after, (
        f"{parity.name}: fast path diverged from reference state: reference reached {ref_after!r}, "
        f"but fast_path reached {fast_after!r}"
    )
    if parity.hooks:
        mismatched = {
            name: (ref_counts[name], fast_counts[name])
            for name in parity.hooks
            if fast_counts[name] != ref_counts[name]
        }
        assert not mismatched, f"{parity.name}: fast path diverged on extension hook invocations: " + "; ".join(
            f"{name}: reference called {expected} time(s), fast_path called {actual} time(s)"
            for name, (expected, actual) in sorted(mismatched.items())
        )
