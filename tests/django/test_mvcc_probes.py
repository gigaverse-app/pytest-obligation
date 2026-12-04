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

import re
import threading
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from uuid import UUID, uuid4

import pytest
from django.db import connection, transaction

from pytest_obligation.crash_histories import ExternalCall
from pytest_obligation.integrations.django.mvcc_probes import (
    django_sql_interleaver,
    interleave_at_sql_boundary,
    probe_concurrent_column_edit,
    probe_lock_wait_freshness,
)
from pytest_obligation.profiles.bounded_ownership import (
    FencedOwnership,
    assert_claim_is_exclusive_across_connections,
)
from pytest_obligation.profiles.eventual_convergence import (
    SupersededSnapshot,
    assert_concurrent_supersede_does_not_write,
    assert_current_snapshot_writes,
    assert_superseded_snapshot_does_not_write,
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


def _reset_mvcc_parent(*, status: str = "ready", note: str = "v1") -> None:
    with connection.cursor() as cursor:
        cursor.execute('UPDATE "mvcc_parent" SET status = %s, note = %s WHERE id = 1', [status, note])


def _ownership_for_claim(
    claim: Callable[[], tuple[int, UUID] | None],
    *,
    match: str = 'FROM "mvcc_parent"',
) -> FencedOwnership:
    return FencedOwnership(
        name="mvcc-claim",
        make_claimable=lambda: _reset_mvcc_parent(status="ready", note="v1"),
        claim=claim,
        fenced_write=lambda _row, _token: True,
        renew_lease=lambda _row, _token: True,
        expire_lease=lambda _row: None,
        reclaim_stalled=lambda _row: None,
        claim_interleaver=django_sql_interleaver(match=match),
    )


def _make_claim(select_sql: str) -> Callable[[], tuple[int, UUID] | None]:
    def claim() -> tuple[int, UUID] | None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(select_sql)
            row = cursor.fetchone()
            if row is None:
                return None
            row_id = int(row[0])
            token = uuid4()
            cursor.execute(
                "UPDATE \"mvcc_parent\" SET status = 'claimed', note = %s WHERE id = %s",
                [str(token), row_id],
            )
            return (row_id, token)

    return claim


def test_sql_boundary_interleaver_catches_non_atomic_claim_and_accepts_row_locked_claims(
    mvcc_tables: None,
) -> None:
    buggy_claim = _make_claim("SELECT id FROM \"mvcc_parent\" WHERE status = 'ready' LIMIT 1")
    with pytest.raises(AssertionError, match="2 of 2 concurrent claims won"):
        assert_claim_is_exclusive_across_connections(_ownership_for_claim(buggy_claim))

    skip_locked_claim = _make_claim(
        "SELECT id FROM \"mvcc_parent\" WHERE status = 'ready' FOR UPDATE SKIP LOCKED LIMIT 1"
    )
    assert_claim_is_exclusive_across_connections(_ownership_for_claim(skip_locked_claim))

    # Blocking FOR UPDATE must NOT deadlock: pg_blocking_pids() releases first() to commit.
    blocking_claim = _make_claim("SELECT id FROM \"mvcc_parent\" WHERE status = 'ready' FOR UPDATE LIMIT 1")
    _reset_mvcc_parent(status="ready", note="v1")
    interleaved = interleave_at_sql_boundary(blocking_claim, blocking_claim, match='FROM "mvcc_parent"')
    assert interleaved.second_blocked is True
    assert interleaved.first is not None
    assert interleaved.second is None
    assert_claim_is_exclusive_across_connections(_ownership_for_claim(blocking_claim))


def _make_snapshot_worker(*, lock_row: bool = False, fence_update: bool = False) -> Callable[[str], None]:
    select_sql = (
        'SELECT note FROM "mvcc_parent" WHERE id = 1 FOR UPDATE'
        if lock_row
        else 'SELECT note FROM "mvcc_parent" WHERE id = 1'
    )

    def worker(snapshot_note: str) -> None:
        scope = transaction.atomic() if lock_row else nullcontext()
        with scope, connection.cursor() as cursor:
            cursor.execute(select_sql)
            row = cursor.fetchone()
            if row is None or str(row[0]) != snapshot_note:
                return
            if fence_update:
                cursor.execute(
                    'UPDATE "mvcc_parent" SET status = %s WHERE id = 1 AND note = %s',
                    [f"rendered-{snapshot_note}", snapshot_note],
                )
            else:
                cursor.execute('UPDATE "mvcc_parent" SET status = %s WHERE id = 1', [f"rendered-{snapshot_note}"])

    return worker


def test_sql_boundary_interleaver_catches_toctou_snapshot_worker_and_accepts_fenced_and_locked_workers(
    mvcc_tables: None,
) -> None:
    def take_snapshot() -> str:
        _reset_mvcc_parent(status="ready", note="v1")
        return "v1"

    def supersede() -> None:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE \"mvcc_parent\" SET status = 'superseded', note = 'v2' WHERE id = 1")

    toctou_binding = SupersededSnapshot(
        name="mvcc-toctou-worker",
        observe=_read_parent,
        take_snapshot=take_snapshot,
        supersede=supersede,
        run_with_snapshot=_make_snapshot_worker(),
        interleave_supersede=django_sql_interleaver(match='FROM "mvcc_parent"'),
    )
    # Sequential proofs pass on the TOCTOU worker; interleaved proof catches it deterministically.
    assert_current_snapshot_writes(toctou_binding)
    assert_superseded_snapshot_does_not_write(toctou_binding)
    with pytest.raises(AssertionError, match="overwrote the superseded state"):
        assert_concurrent_supersede_does_not_write(toctou_binding)

    fenced_binding = toctou_binding.model_copy(
        update={"name": "mvcc-fenced-worker", "run_with_snapshot": _make_snapshot_worker(fence_update=True)}
    )
    assert_concurrent_supersede_does_not_write(fenced_binding)

    locked_binding = toctou_binding.model_copy(
        update={"name": "mvcc-locked-worker", "run_with_snapshot": _make_snapshot_worker(lock_row=True)}
    )
    assert_concurrent_supersede_does_not_write(locked_binding)


def test_sql_boundary_interleaver_supports_before_boundary_regex_on_match_and_guards(mvcc_tables: None) -> None:
    _reset_mvcc_parent(status="ready", note="v1")

    def first_update() -> str:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE \"mvcc_parent\" SET note = 'first' WHERE id = 1")
        return "first"

    def second_read() -> tuple[str, str]:
        return _read_parent()

    # Pausing BEFORE first_update executes means second_read observes the pre-update note ('v1').
    outcome = interleave_at_sql_boundary(
        first_update,
        second_read,
        match=re.compile(r'UPDATE\s+"mvcc_parent"'),
        when="before",
    )
    assert outcome.second == ("ready", "v1")
    assert outcome.second_blocked is False
    assert _read_parent() == ("ready", "first")

    # on_match=2 skips the first matching statement and pauses after the second.
    def two_updates() -> str:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE \"mvcc_parent\" SET note = 'step-1' WHERE id = 1")
            cursor.execute("UPDATE \"mvcc_parent\" SET note = 'step-2' WHERE id = 1")
            cursor.execute("UPDATE \"mvcc_parent\" SET note = 'step-3' WHERE id = 1")
        return "done"

    second_boundary = interleave_at_sql_boundary(
        two_updates,
        second_read,
        match='UPDATE "mvcc_parent"',
        when="after",
        on_match=2,
    )
    assert second_boundary.second == ("ready", "step-2")
    assert _read_parent() == ("ready", "step-3")

    with pytest.raises(AssertionError, match="positive control failed.*never reaching match 1"):
        interleave_at_sql_boundary(
            _read_parent,
            _read_parent,
            match="NON_EXISTENT_TABLE",
        )

    with pytest.raises(AssertionError, match="match string must be non-empty"):
        interleave_at_sql_boundary(_read_parent, _read_parent, match="")


@pytest.mark.parametrize("swallow_timeout", [False, True])
def test_interleaver_refuses_to_resume_without_a_confirmed_database_wait(
    mvcc_tables: None, swallow_timeout: bool
) -> None:
    first_finished = threading.Event()

    def first() -> None:
        try:
            _read_parent()
        except TimeoutError:
            if not swallow_timeout:
                raise
        finally:
            first_finished.set()

    def waiting_in_python() -> None:
        assert first_finished.wait(3)

    with pytest.raises(TimeoutError, match="second.*neither finished nor blocked"):
        interleave_at_sql_boundary(first, waiting_in_python, match='FROM "mvcc_parent"', timeout=0.25)
