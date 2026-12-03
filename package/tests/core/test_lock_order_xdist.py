"""Cross-worker lock-order verification across pytest-xdist workers."""

import pytest

from pytest_obligation.lock_order import (
    LockSequence,
    dump_lock_sequences,
    load_lock_sequences,
)


def test_lock_sequence_serialization_round_trip() -> None:
    sequences = [
        LockSequence(
            label="test_one",
            tables=("alpha", "beta", "gamma"),
            without_waiting=frozenset({"alpha"}),
            unordered_groups=(frozenset({"beta", "gamma"}),),
        )
    ]
    assert load_lock_sequences(dump_lock_sequences(sequences)) == sequences


def test_opposing_lock_orders_across_xdist_workers_fail_session(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("""
        import pytest
        from pytest_obligation.lock_order import LockSequence, record_lock_sequences

        @pytest.fixture
        def emit_in_teardown(request):
            recorded = []
            yield recorded
            record_lock_sequences(recorded)

        def test_alpha_then_beta(emit_in_teardown):
            emit_in_teardown.append(LockSequence(label="test_alpha_then_beta", tables=("alpha", "beta")))

        def test_beta_then_alpha(emit_in_teardown):
            emit_in_teardown.append(LockSequence(label="test_beta_then_alpha", tables=("beta", "alpha")))
    """)
    result = pytester.runpytest_subprocess("-q", "-n", "2", "--dist=loadscope")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    output = result.stdout.str()
    assert "inconsistent row-lock order" in output
    assert "alpha -> beta  (in test_alpha_then_beta)" in output
    assert "beta -> alpha  (in test_beta_then_alpha)" in output


def test_consistent_and_non_waiting_lock_orders_across_xdist_workers_pass(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("""
        from pytest_obligation.lock_order import LockSequence, record_lock_sequences

        def test_one():
            record_lock_sequences([
                LockSequence(label="one", tables=("alpha", "beta"), without_waiting=frozenset({"alpha"})),
            ])

        def test_two():
            record_lock_sequences([
                LockSequence(label="two", tables=("beta", "alpha"), without_waiting=frozenset({"alpha"})),
                LockSequence(
                    label="two-unordered",
                    tables=("gamma", "delta"),
                    unordered_groups=(frozenset({"gamma", "delta"}),),
                ),
            ])

        def test_three():
            record_lock_sequences([
                LockSequence(label="three", tables=("delta", "gamma")),
            ])
    """)
    result = pytester.runpytest_subprocess("-q", "-n", "2")
    assert result.ret == pytest.ExitCode.OK
