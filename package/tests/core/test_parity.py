"""Fast-path and extension-hook parity tests, in both directions."""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from pytest_obligation import ExternalCall, FastPathParity, ObligationContractDesignError, assert_fast_path_parity


class _Service:
    def __init__(self) -> None:
        self.state = "pending"
        self.audit: list[str] = []

    def on_reject(self, reason: str) -> None:
        self.audit.append(reason)

    def reference_path(self) -> None:
        self.state = "rejected"
        self.on_reject("policy")

    def matching_fast_path(self) -> None:
        self.state = "rejected"
        self.on_reject("policy")

    def hook_skipping_fast_path(self) -> None:
        # Reaches the same state while silently bypassing the overridable hook.
        self.state = "rejected"
        self.audit.append("policy")

    def state_diverging_fast_path(self) -> None:
        self.state = "failed"
        self.on_reject("policy")


def test_matching_fast_path_passes_state_and_hook_parity() -> None:
    parity = FastPathParity(
        name="claim rejection",
        arrange=_Service,
        reference=lambda svc: svc.reference_path(),
        fast_path=lambda svc: svc.matching_fast_path(),
        observe=lambda svc: (svc.state, tuple(svc.audit)),
        hooks={"on_reject": ExternalCall(_Service, "on_reject")},
    )
    assert_fast_path_parity(parity)


def test_fast_path_that_skips_overridable_hook_is_rejected() -> None:
    parity = FastPathParity(
        name="claim rejection",
        arrange=_Service,
        reference=lambda svc: svc.reference_path(),
        fast_path=lambda svc: svc.hook_skipping_fast_path(),
        observe=lambda svc: (svc.state, tuple(svc.audit)),
        hooks={"on_reject": ExternalCall(_Service, "on_reject")},
    )
    with pytest.raises(
        AssertionError,
        match=r"diverged on extension hook invocations: on_reject: reference called 1 time\(s\), fast_path called 0 time\(s\)",
    ):
        assert_fast_path_parity(parity)


def test_fast_path_with_different_observable_state_is_rejected() -> None:
    parity = FastPathParity(
        name="claim rejection",
        arrange=_Service,
        reference=lambda svc: svc.reference_path(),
        fast_path=lambda svc: svc.state_diverging_fast_path(),
        observe=lambda svc: (svc.state, tuple(svc.audit)),
        hooks={"on_reject": ExternalCall(_Service, "on_reject")},
    )
    with pytest.raises(AssertionError, match="fast path diverged from reference state"):
        assert_fast_path_parity(parity)


def test_positive_controls_reject_noop_reference_and_uncalled_hook() -> None:
    with pytest.raises(AssertionError, match="reference path left the observation unchanged"):
        assert_fast_path_parity(
            FastPathParity(
                name="noop",
                arrange=_Service,
                reference=lambda _svc: None,
                fast_path=lambda _svc: None,
                observe=lambda svc: svc.state,
            )
        )

    class _Unused:
        def hook(self) -> None:
            pass

    with pytest.raises(AssertionError, match="never called declared hook\\(s\\) \\['unused'\\]"):
        assert_fast_path_parity(
            FastPathParity(
                name="uncalled hook",
                arrange=_Service,
                reference=lambda svc: svc.reference_path(),
                fast_path=lambda svc: svc.matching_fast_path(),
                observe=lambda svc: svc.state,
                hooks={"unused": ExternalCall(_Unused, "hook")},
            )
        )


def test_design_errors_reject_blank_or_duplicate_hook_seams_and_scope_closes() -> None:
    with pytest.raises(ObligationContractDesignError, match="non-blank"):
        FastPathParity(
            name="blank",
            arrange=_Service,
            reference=lambda svc: svc.reference_path(),
            fast_path=lambda svc: svc.matching_fast_path(),
            observe=lambda svc: svc.state,
            hooks={" ": ExternalCall(_Service, "on_reject")},
        )

    with pytest.raises(ObligationContractDesignError, match="wrap the same seam"):
        FastPathParity(
            name="duplicate",
            arrange=_Service,
            reference=lambda svc: svc.reference_path(),
            fast_path=lambda svc: svc.matching_fast_path(),
            observe=lambda svc: svc.state,
            hooks={
                "first": ExternalCall(_Service, "on_reject"),
                "second": ExternalCall(_Service, "on_reject"),
            },
        )

    closed: list[bool] = []

    @contextmanager
    def scoped() -> Iterator[_Service]:
        closed.append(False)
        try:
            yield _Service()
        finally:
            closed[-1] = True

    assert_fast_path_parity(
        FastPathParity(
            name="scoped",
            arrange=scoped,
            reference=lambda svc: svc.reference_path(),
            fast_path=lambda svc: svc.matching_fast_path(),
            observe=lambda svc: svc.state,
            hooks={"on_reject": ExternalCall(_Service, "on_reject")},
        )
    )
    assert closed == [True, True]


def test_a_noop_fast_path_cannot_start_already_at_the_expected_state() -> None:
    states = iter([{"value": 0}, {"value": 1}])
    with pytest.raises(AssertionError, match="initial"):
        assert_fast_path_parity(
            FastPathParity(
                name="different seeds",
                arrange=lambda: next(states),
                reference=lambda row: row.update(value=1),
                fast_path=lambda row: None,
                observe=lambda row: row["value"],
            )
        )


def test_unrelated_thread_cannot_supply_a_missing_hook():
    from concurrent.futures import ThreadPoolExecutor

    def fast(svc):
        svc.hook_skipping_fast_path()
        with ThreadPoolExecutor(1) as pool:
            pool.submit(_Service().on_reject, "unrelated").result()

    parity = FastPathParity(
        name="overlapping publisher",
        arrange=_Service,
        reference=_Service.reference_path,
        fast_path=fast,
        observe=lambda svc: (svc.state, tuple(svc.audit)),
        hooks={"reject": ExternalCall(_Service, "on_reject")},
    )
    with pytest.raises(AssertionError, match="fast_path called 0"):
        assert_fast_path_parity(parity)
