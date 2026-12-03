"""
PostgreSQL MVCC lock-wait freshness and concurrent column-edit probes, in both directions.

Every test runs against real PostgreSQL concurrency:
* A buggy single-CTE claim that locks parent row X and checks child table Y in
  the same statement sees the pre-commit snapshot (0 child rows) after waiting
  on Session 1's lock; a two-statement claim that locks X and then reads Y sees
  the newly committed child row.
* A settlement path that saves a stale ORM object without ``update_fields``
  clobbers an unrelated column edited during external I/O; updating only its
  owned columns preserves the concurrent edit.
"""

from collections.abc import Iterator

import pytest
from django.db import connection, transaction

from pytest_obligation.crash_histories import ExternalCall
from pytest_obligation.integrations.django.mvcc_probes import (
    probe_concurrent_column_edit,
    probe_lock_wait_freshness,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def mvcc_tables() -> Iterator[None]:
    with connection.cursor() as cursor:
        cursor.execute('CREATE TABLE "mvcc_parent" (id integer PRIMARY KEY, status text NOT NULL, note text NOT NULL)')
        cursor.execute('CREATE TABLE "mvcc_child" (id integer PRIMARY KEY, parent_id integer NOT NULL)')
        cursor.execute("INSERT INTO \"mvcc_parent\" VALUES (1, 'ready', 'initial')")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE "mvcc_child", "mvcc_parent"')


def test_lock_wait_freshness_catches_single_cte_read_committed_snapshot_bug(mvcc_tables: None) -> None:
    def session1_locks_parent_and_inserts_child() -> None:
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM "mvcc_parent" WHERE id = 1 FOR UPDATE')
            cursor.execute('INSERT INTO "mvcc_child" (id, parent_id) VALUES (10, 1)')

    def buggy_single_cte_claim() -> int:
        # PostgreSQL READ COMMITTED re-checks mvcc_parent via EvalPlanQual after the lock wait,
        # but the sibling CTE scanning mvcc_child STILL uses the pre-commit statement snapshot!
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                'WITH locked AS (SELECT id FROM "mvcc_parent" WHERE id = 1 FOR UPDATE), '
                'existing AS (SELECT count(*) AS n FROM "mvcc_child" WHERE parent_id = 1) '
                "SELECT existing.n FROM locked, existing"
            )
            row = cursor.fetchone()
            assert row is not None
            return int(row[0])

    result = probe_lock_wait_freshness(session1_locks_parent_and_inserts_child, buggy_single_cte_claim)
    assert result.blocked is True
    # The single-CTE query missed Session 1's committed child row!
    assert result.value == 0


def test_lock_wait_freshness_passes_when_child_is_read_after_acquiring_lock(mvcc_tables: None) -> None:
    def session1_locks_parent_and_inserts_child() -> None:
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM "mvcc_parent" WHERE id = 1 FOR UPDATE')
            cursor.execute('INSERT INTO "mvcc_child" (id, parent_id) VALUES (10, 1)')

    def two_step_fresh_snapshot_claim() -> int:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('SELECT id FROM "mvcc_parent" WHERE id = 1 FOR UPDATE')
            cursor.fetchone()
            # Fresh statement after lock acquisition takes a fresh READ COMMITTED snapshot.
            cursor.execute('SELECT count(*) FROM "mvcc_child" WHERE parent_id = 1')
            row = cursor.fetchone()
            assert row is not None
            return int(row[0])

    result = probe_lock_wait_freshness(session1_locks_parent_and_inserts_child, two_step_fresh_snapshot_claim)
    assert result.blocked is True
    assert result.value == 1


def test_lock_wait_freshness_refuses_non_blocking_waiter_by_default(mvcc_tables: None) -> None:
    def session1_locks_parent() -> None:
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM "mvcc_parent" WHERE id = 1 FOR UPDATE')

    def skip_locked_waiter() -> list[int]:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('SELECT id FROM "mvcc_parent" WHERE id = 1 FOR UPDATE SKIP LOCKED')
            return [int(row[0]) for row in cursor.fetchall()]

    with pytest.raises(AssertionError, match="without blocking on the holder's row lock"):
        probe_lock_wait_freshness(session1_locks_parent, skip_locked_waiter)

    relaxed = probe_lock_wait_freshness(session1_locks_parent, skip_locked_waiter, require_block=False)
    assert relaxed.blocked is False
    assert relaxed.value == []


class _Provider:
    def call(self) -> str:
        return "ok"


def _read_parent() -> tuple[str, str]:
    with connection.cursor() as cursor:
        cursor.execute('SELECT status, note FROM "mvcc_parent" WHERE id = 1')
        row = cursor.fetchone()
        assert row is not None
        return (str(row[0]), str(row[1]))


def test_concurrent_column_edit_catches_stale_full_row_overwrite_and_accepts_scoped_update(mvcc_tables: None) -> None:
    provider = _Provider()

    def concurrent_note_edit() -> None:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE \"mvcc_parent\" SET note = 'edited-in-flight' WHERE id = 1")

    def stale_full_row_settlement() -> None:
        _status, stale_note = _read_parent()
        provider.call()
        with connection.cursor() as cursor:
            # Bug: writes back stale_note loaded before external I/O.
            cursor.execute('UPDATE "mvcc_parent" SET status = %s, note = %s WHERE id = 1', ["done", stale_note])

    probe_concurrent_column_edit(
        ExternalCall(provider, "call"),
        stale_full_row_settlement,
        concurrent_note_edit,
    )
    assert _read_parent() == ("done", "initial")  # concurrent edit was lost!

    # Reset and verify a column-scoped update preserves the concurrent edit.
    with connection.cursor() as cursor:
        cursor.execute("UPDATE \"mvcc_parent\" SET status = 'ready', note = 'initial' WHERE id = 1")

    def scoped_column_settlement() -> None:
        _read_parent()
        provider.call()
        with connection.cursor() as cursor:
            cursor.execute('UPDATE "mvcc_parent" SET status = %s WHERE id = 1', ["done"])

    probe_concurrent_column_edit(
        ExternalCall(provider, "call"),
        scoped_column_settlement,
        concurrent_note_edit,
    )
    assert _read_parent() == ("done", "edited-in-flight")


def test_concurrent_column_edit_fails_positive_control_when_seam_is_unreached(mvcc_tables: None) -> None:
    provider = _Provider()
    with pytest.raises(AssertionError, match="positive control failed.*never reaching call 1"):
        probe_concurrent_column_edit(
            ExternalCall(provider, "call"),
            lambda: None,
            lambda: None,
        )


@pytest.mark.django_db(transaction=True, databases=["default", "replica"])
def test_lock_wait_worker_uses_deadlines_on_requested_alias() -> None:
    from django.db import connections

    def waiter() -> str:
        with connections["replica"].cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            return cursor.fetchone()[0]

    observed = probe_lock_wait_freshness(lambda: None, waiter, using="replica", timeout=1, require_block=False)
    assert observed.value == "1s"


def test_concurrent_edit_waits_for_the_result_of_a_sync_sdk(mvcc_tables):
    import asyncio

    events = []

    class Provider:
        async def send(self):
            events.append("effect")

        def submit(self):
            return self.send()

    provider = Provider()
    probe_concurrent_column_edit(
        ExternalCall(provider, "submit"), lambda: asyncio.run(provider.submit()), lambda: events.append("edit")
    )
    assert events == ["effect", "edit"]


def test_transition_cannot_swallow_the_edit_deadline(mvcc_tables):
    import threading

    provider = _Provider()
    release = threading.Event()
    finished = threading.Event()

    def edit():
        try:
            release.wait(10)
        finally:
            finished.set()

    def handles_provider_timeout():
        try:
            provider.call()
        except TimeoutError:
            pass

    try:
        with pytest.raises(TimeoutError, match="database worker"):
            probe_concurrent_column_edit(ExternalCall(provider, "call"), handles_provider_timeout, edit, timeout=0.1)
    finally:
        release.set()
        assert finished.wait(5)


def test_awaiting_a_deferred_result_after_probe_exit_cannot_edit_the_next_arrangement(mvcc_tables):
    import asyncio

    events = []
    pending = []

    class Provider:
        async def send(self):
            events.append("effect")

        def submit(self):
            return self.send()

    provider = Provider()
    with pytest.raises(AssertionError, match="never reaching call"):
        probe_concurrent_column_edit(
            ExternalCall(provider, "submit"),
            lambda: pending.append(provider.submit()),
            lambda: events.append("late edit"),
        )
    asyncio.run(pending.pop())
    assert events == ["effect"]
