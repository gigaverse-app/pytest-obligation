"""Cross-worker lock-order verification across pytest-xdist workers."""

import pytest

from pytest_obligation.lock_order import (
    LockSequence,
    capture_lock_reports,
    dump_lock_sequences,
    load_lock_sequences,
    record_lock_sequences,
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


def test_record_lock_sequences_ignores_empty_batches() -> None:
    with capture_lock_reports() as queue:
        record_lock_sequences(())
        assert list(queue) == []


def test_opposing_lock_orders_across_xdist_workers_fail_session(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        test_forward="""
            from concurrent.futures import ThreadPoolExecutor
            import pytest
            from pytest_obligation.lock_order import LockSequence, record_lock_sequences

            @pytest.fixture
            def setup_lock(worker_id):
                sequence = LockSequence(label=worker_id, tables=("alpha", "beta"))
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(record_lock_sequences, [sequence]).result()

            def test_forward(setup_lock):
                pass
        """,
        test_reverse="""
            import pytest
            from pytest_obligation.lock_order import LockSequence, record_lock_sequences

            @pytest.fixture
            def teardown_lock(worker_id):
                yield
                record_lock_sequences([LockSequence(label=worker_id, tables=("beta", "alpha"))])

            def test_reverse(teardown_lock):
                pass
        """,
    )
    result = pytester.runpytest_subprocess("-q", "-n", "2", "--dist=loadfile")
    result.assert_outcomes(passed=2)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    output = result.stdout.str()
    assert any(
        f"alpha -> beta  (in gw{forward})" in output and f"beta -> alpha  (in gw{reverse})" in output
        for forward, reverse in ((0, 1), (1, 0))
    )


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
