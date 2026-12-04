"""
The lock-order recorder: what it classifies, what it records per transaction, and the cycles it rejects.

A conforming order passes and a reversed one fails, naming a witness transaction
for every edge of the cycle. The recorder is exercised on real transactions
against real tables, and on the statements Django's ORM actually generates.
"""

import threading
from collections.abc import Iterator
from typing import Any

import pytest
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext

from pytest_obligation.integrations._internal.postgres_sql import bare_identifiers
from pytest_obligation.integrations.django import lifecycle_references as ref
from pytest_obligation.integrations.django import lock_order as lock_order_module
from pytest_obligation.integrations.django.lock_order import (
    LockOrderRecorder,
    LockSequence,
    RowLock,
    assert_consistent_lock_order,
    locked_tables,
    record_lock_order,
    recording_against_the_ledger,
    row_locks,
)

# The fixtures the recorder ships, registered the way an adopter's conftest does.
from pytest_obligation.integrations.django.lock_order import lock_order as lock_order  # noqa: F401,PLC0414
from pytest_obligation.integrations.django.lock_order import (  # noqa: F401,PLC0414
    lock_order_pg_locks as lock_order_pg_locks,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('SELECT "room"."id" FROM "room" WHERE "room"."id" = %s FOR UPDATE', ("room",)),
        ('SELECT * FROM "egress" INNER JOIN "room" ON (...) WHERE x FOR UPDATE', ("egress", "room")),
        ('SELECT * FROM "egress" INNER JOIN "room" ON (...) FOR UPDATE OF "egress"', ("egress",)),
        ('SELECT * FROM "a" JOIN "b" ON (...) FOR NO KEY UPDATE SKIP LOCKED', ("a", "b")),
        ('UPDATE "room" SET "status" = %s WHERE "room"."id" = %s', ("room",)),
        ('DELETE FROM "egress" WHERE "egress"."id" IN (%s)', ("egress",)),
        ('SELECT "room"."id" FROM "room" WHERE "room"."id" = %s', ()),
        ('INSERT INTO "room" ("id") VALUES (%s)', ()),
        # A subquery's rows are read, not locked: FOR UPDATE locks the rows of its own query level.
        (
            'SELECT "work"."id" FROM "work" WHERE "work"."product_id" IN '
            '(SELECT U0."id" FROM "product" U0 WHERE U0."x" = %s) FOR UPDATE',
            ("work",),
        ),
        ('UPDATE "work" SET "s" = 1 WHERE "work"."id" IN (SELECT U0."id" FROM "product" U0)', ("work",)),
        # sqlcommenter and friends put a comment first; PostgreSQL still runs an UPDATE.
        ('/* controller=job */ UPDATE "work" SET "s" = 1', ("work",)),
        ('/* a /* nested */ comment */ SELECT "work"."id" FROM "work" FOR UPDATE', ("work",)),
        # A parenthesis inside a string literal or a comment opens nothing.
        ('SELECT "work"."id" FROM "work" WHERE "work"."name" = \'(\' FOR UPDATE', ("work",)),
        ('SELECT "work"."id" /* ( */ FROM "work" -- (\n WHERE "work"."id" = 1 FOR UPDATE', ("work",)),
        ('SELECT "work"."id" FROM "work" WHERE "work"."body" = $body$ ) ( $body$ FOR UPDATE', ("work",)),
        # A data-modifying CTE locks its own target, before the statement it feeds.
        (
            'WITH "moved" AS (UPDATE "work" SET "s" = 1 WHERE "work"."id" = 1 RETURNING "work"."owner_id") '
            'SELECT "owner"."id" FROM "owner" WHERE "owner"."id" IN (SELECT "owner_id" FROM "moved") FOR UPDATE',
            ("work", "owner"),
        ),
        ('WITH "gone" AS (DELETE FROM "a" WHERE "a"."id" = 1 RETURNING "a"."id") DELETE FROM "b"', ("a", "b")),
        ('WITH "c" AS MATERIALIZED (SELECT "a"."id" FROM "a" FOR UPDATE) SELECT 1', ("a",)),
        ('WITH "plain" AS (SELECT "a"."id" FROM "a") SELECT "b"."id" FROM "b" FOR UPDATE', ("b",)),
        # Writes that lock the rows they change, however they are spelled.
        ('UPDATE ONLY "a" SET "s" = %s', ("a",)),
        ('DELETE FROM ONLY "a" WHERE "id" = %s', ("a",)),
        ('MERGE INTO "a" USING "b" ON "a"."id" = "b"."id" WHEN MATCHED THEN UPDATE SET "x" = 1', ("a",)),
        ('INSERT INTO "a" ("id") VALUES (%s) ON CONFLICT ("id") DO UPDATE SET "x" = EXCLUDED."x"', ("a",)),
        ('INSERT INTO "a" ("id") VALUES (%s) ON CONFLICT DO NOTHING', ()),
        # A subquery with its own FOR UPDATE locks its rows, before the statement it feeds.
        (
            'UPDATE "a" SET "s" = 1 WHERE "a"."id" IN (SELECT U0."id" FROM "b" U0 LIMIT 1 FOR UPDATE SKIP LOCKED)',
            ("b", "a"),
        ),
        # An E'' literal's backslash escape does not end it.
        ("""SELECT "a"."id" FROM "a" WHERE "a"."n" = E'\\'(' FOR UPDATE""", ("a",)),
        # A parenthesis inside a quoted identifier opens nothing either.
        ('SELECT "a"."weird(" FROM "a" FOR UPDATE', ("a",)),
        # FOR UPDATE OF names aliases, quoted or not.
        ('SELECT "a"."id" FROM "a" INNER JOIN "b" T3 ON ("a"."b_id" = T3."id") FOR UPDATE OF "a", T3', ("a", "b")),
        # Share locks and table locks are not recorded (documented).
        ('SELECT "work"."id" FROM "work" WHERE "work"."id" = 1 FOR SHARE', ()),
        ('LOCK TABLE "work" IN EXCLUSIVE MODE', ()),
    ],
    ids=[
        "for-update",
        "join",
        "for-update-of",
        "no-key-skip-locked",
        "update",
        "delete",
        "plain-read",
        "insert",
        "subquery-in-select",
        "subquery-in-update",
        "comment-before-update",
        "nested-comment-before-select",
        "paren-in-a-string",
        "paren-in-comments",
        "paren-in-a-dollar-quote",
        "cte-update-then-select-for-update",
        "cte-delete-then-delete",
        "materialized-cte-for-update",
        "read-only-cte",
        "update-only",
        "delete-only",
        "merge",
        "insert-on-conflict-update",
        "insert-on-conflict-nothing",
        "subquery-for-update",
        "e-string",
        "paren-in-a-quoted-identifier",
        "for-update-of-alias",
        "for-share",
        "lock-table",
    ],
)
def test_locked_tables_classifies_row_locking_statements(sql: str, expected: tuple[str, ...]) -> None:
    assert locked_tables(sql) == expected


def test_locked_tables_reads_what_the_orm_really_emits() -> None:
    with ref.lifecycle_attempt_table():
        pk = ref.LifecycleAttempt.objects.create(status=ref.Status.RUNNING).pk
        table = ref.LifecycleAttempt._meta.db_table
        with CaptureQueriesContext(connection) as captured, transaction.atomic():
            ref.LifecycleAttempt.objects.select_for_update().get(pk=pk)
            ref.LifecycleAttempt.objects.filter(pk=pk).update(status=ref.Status.COMPLETE)
            ref.LifecycleAttempt.objects.filter(pk=pk).delete()
        classified = [locked_tables(query["sql"]) for query in captured.captured_queries]
    assert [tables for tables in classified if tables] == [(table,), (table,), (table,)]


def test_consistent_orders_pass() -> None:
    assert_consistent_lock_order(
        [
            LockSequence(label="producer", tables=("owner", "work")),
            LockSequence(label="worker", tables=("owner", "work", "receipt")),
            LockSequence(label="reaper", tables=("work", "receipt")),
        ]
    )


def test_a_reversed_order_names_both_witness_transactions() -> None:
    with pytest.raises(AssertionError) as failure:
        assert_consistent_lock_order(
            [
                LockSequence(label="completion", tables=("room", "egress")),
                LockSequence(label="terminal failure", tables=("egress", "room")),
            ]
        )
    message = str(failure.value)
    assert "room -> egress  (in completion)" in message
    assert "egress -> room  (in terminal failure)" in message


def test_a_longer_cycle_is_detected() -> None:
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(
            [
                LockSequence(label="one", tables=("a", "b")),
                LockSequence(label="two", tables=("b", "c")),
                LockSequence(label="three", tables=("c", "a")),
            ]
        )


@pytest.fixture
def two_tables() -> Iterator[None]:
    with connection.cursor() as cursor:
        for name in ("lock_order_a", "lock_order_b"):
            cursor.execute(f'CREATE TABLE "{name}" (id integer PRIMARY KEY)')
            cursor.execute(f'INSERT INTO "{name}" VALUES (1)')
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE "lock_order_a", "lock_order_b"')


def _lock(*tables: str) -> None:
    with connection.cursor() as cursor:
        for table in tables:
            cursor.execute(f'SELECT id FROM "{table}" WHERE id = 1 FOR UPDATE')


def test_the_first_lock_order_of_each_outermost_transaction_is_recorded(two_tables: None) -> None:
    with record_lock_order("probe") as recorder:
        with transaction.atomic():
            _lock("lock_order_a")
            with transaction.atomic():  # A savepoint does not start a new sequence.
                _lock("lock_order_b", "lock_order_a")
        with transaction.atomic():
            _lock("lock_order_a")  # One table carries no order.
        _lock("lock_order_b", "lock_order_a")  # Outside a transaction nothing is held.
    assert [(item.label, item.tables) for item in recorder.sequences] == [("probe", ("lock_order_a", "lock_order_b"))]


def test_a_reversed_order_across_two_real_transactions_is_rejected(two_tables: None) -> None:
    with record_lock_order("a first") as forward:
        with transaction.atomic():
            _lock("lock_order_a", "lock_order_b")
    with record_lock_order("b first") as reverse:
        with transaction.atomic():
            _lock("lock_order_b", "lock_order_a")
    assert_consistent_lock_order(forward.sequences)
    with pytest.raises(AssertionError, match="b first"):
        assert_consistent_lock_order([*forward.sequences, *reverse.sequences])


def test_another_threads_transaction_neither_starts_nor_ends_a_sequence(two_tables: None) -> None:
    inside, release = threading.Event(), threading.Event()

    def other_thread() -> None:
        try:
            with transaction.atomic():
                inside.set()
                release.wait(timeout=10)
        finally:
            connection.close()

    thread = threading.Thread(target=other_thread)
    with record_lock_order("main") as recorder:
        with transaction.atomic():
            thread.start()
            assert inside.wait(timeout=10)
            _lock("lock_order_a", "lock_order_b")
        # The other thread's block is still open: it must not hold this sequence back.
        sequences_before_release = list(recorder.sequences)
        release.set()
        thread.join(timeout=10)
    assert [item.tables for item in sequences_before_release] == [("lock_order_a", "lock_order_b")]


@pytest.fixture
def fresh_ledger(monkeypatch: pytest.MonkeyPatch) -> list[LockSequence]:
    ledger: list[LockSequence] = []
    monkeypatch.setattr(lock_order_module, "LOCK_ORDER_LEDGER", ledger)
    return ledger


def test_a_later_transaction_is_checked_against_every_earlier_one(
    two_tables: None, fresh_ledger: list[LockSequence]
) -> None:
    with recording_against_the_ledger("first test"):
        with transaction.atomic():
            _lock("lock_order_a", "lock_order_b")
    assert [item.label for item in fresh_ledger] == ["first test"]
    with pytest.raises(AssertionError, match=r"(?s)first test.*second test|second test.*first test"):
        with recording_against_the_ledger("second test"):
            with transaction.atomic():
                _lock("lock_order_b", "lock_order_a")


def test_the_shipped_fixture_records_this_tests_transactions(two_tables: None, lock_order: object) -> None:
    with transaction.atomic():
        _lock("lock_order_a", "lock_order_b")
    assert [item.tables for item in lock_order.sequences] == [("lock_order_a", "lock_order_b")]  # type: ignore[attr-defined]


def test_a_transaction_that_failed_to_open_does_not_silence_the_recorder(two_tables: None) -> None:
    # A durable block nested in another raises from __enter__, and Django never calls its __exit__:
    # counting the entry would leave the recorder one level deep, merging every later transaction.
    with record_lock_order("probe") as recorder:
        with transaction.atomic(), pytest.raises(RuntimeError), transaction.atomic(durable=True):
            pass
        with transaction.atomic():
            _lock("lock_order_a", "lock_order_b")
        with transaction.atomic():
            _lock("lock_order_b", "lock_order_a")
    assert [item.tables for item in recorder.sequences] == [
        ("lock_order_a", "lock_order_b"),
        ("lock_order_b", "lock_order_a"),
    ]
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(recorder.sequences)


def test_a_rejected_sequence_does_not_join_the_ledger(two_tables: None, fresh_ledger: list[LockSequence]) -> None:
    # Recorded before the check, the cycle would fail every later test that uses the fixture, in teardown.
    with recording_against_the_ledger("first test"):
        with transaction.atomic():
            _lock("lock_order_a", "lock_order_b")
    with pytest.raises(AssertionError, match="deadlock"), recording_against_the_ledger("second test"):
        with transaction.atomic():
            _lock("lock_order_b", "lock_order_a")
    assert [item.label for item in fresh_ledger] == ["first test"]
    with recording_against_the_ledger("a later test that locks nothing"):
        pass


def test_another_aliass_transaction_neither_starts_nor_ends_a_sequence(
    two_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The recorder watches one alias; Atomic is patched class-wide, so another alias's block must not count.
    # The other alias is simulated: its Atomic enters and exits without a connection.
    real_enter, real_exit = transaction.Atomic.__enter__, transaction.Atomic.__exit__

    def enter(self: transaction.Atomic) -> None:
        return None if self.using == "other" else real_enter(self)

    def exit(self: transaction.Atomic, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        return None if self.using == "other" else real_exit(self, exc_type, exc_value, traceback)

    monkeypatch.setattr(transaction.Atomic, "__enter__", enter)
    monkeypatch.setattr(transaction.Atomic, "__exit__", exit)
    with record_lock_order("default only") as recorder:
        with transaction.atomic(using="other"):
            with transaction.atomic():
                _lock("lock_order_a")
            with transaction.atomic():
                _lock("lock_order_b")
    # Two one-table transactions on default: no order. Merged under the other alias's block, a false (a, b).
    assert recorder.sequences == []


def test_a_lock_taken_without_waiting_adds_no_edge_into_it() -> None:
    # SKIP LOCKED and NOWAIT never wait, so the transaction taking them cannot be the one a deadlock waits in.
    assert_consistent_lock_order(
        [
            LockSequence(label="claims a, then locks b", tables=("a", "b"), without_waiting=frozenset({"a"})),
            LockSequence(label="locks b, then claims a", tables=("b", "a"), without_waiting=frozenset({"a"})),
        ]
    )
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(
            [
                LockSequence(label="claims a, then locks b", tables=("a", "b")),
                LockSequence(label="locks b, then claims a", tables=("b", "a")),
            ]
        )


@pytest.mark.parametrize("clause", ["SKIP LOCKED", "NOWAIT"])
def test_the_recorder_marks_a_claim_that_never_waits(two_tables: None, clause: str) -> None:
    with record_lock_order("claim") as recorder:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(f'SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE {clause}')
            cursor.execute('SELECT id FROM "lock_order_b" WHERE id = 1 FOR UPDATE')
            cursor.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE SKIP LOCKED')
    assert [(item.tables, item.without_waiting) for item in recorder.sequences] == [
        (("lock_order_a", "lock_order_b"), frozenset({"lock_order_a"}))
    ]


def test_a_table_also_locked_with_waiting_is_not_marked(two_tables: None) -> None:
    with record_lock_order("claim") as recorder:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE SKIP LOCKED')
            cursor.execute('SELECT id FROM "lock_order_b" WHERE id = 1 FOR UPDATE')
            cursor.execute('UPDATE "lock_order_a" SET id = 1 WHERE id = 1')
    assert [item.without_waiting for item in recorder.sequences] == [frozenset()]


@pytest.mark.parametrize(
    ("sql", "waits"),
    [
        ('SELECT "a"."id" FROM "a" FOR UPDATE SKIP LOCKED', False),
        ('SELECT "a"."id" FROM "a" FOR UPDATE NOWAIT', False),
        ('SELECT "a"."id" FROM "a" FOR UPDATE', True),
        ('UPDATE "a" SET "s" = 1', True),
    ],
)
def test_row_locks_says_whether_a_lock_waits(sql: str, waits: bool) -> None:
    assert row_locks(sql) == (RowLock(table="a", waits=waits),)


@pytest.mark.parametrize(
    ("sql", "classified"),
    [
        # Only the first locking clause is read: `b`, locked by the second, is missed.
        (
            'SELECT * FROM "a" JOIN "b" ON (x) FOR UPDATE OF "a" SKIP LOCKED FOR UPDATE OF "b"',
            (RowLock(table="a", waits=False),),
        ),
        # A comma join names only its first table.
        ('SELECT * FROM "a", "b" WHERE x FOR UPDATE', (RowLock(table="a"),)),
    ],
    ids=["second-locking-clause", "comma-join"],
)
def test_documented_blind_spots_classify_as_the_docstring_says(sql: str, classified: tuple[RowLock, ...]) -> None:
    # Django emits neither shape. Fixing one should update the module docstring with this case.
    assert row_locks(sql) == classified


@pytest.mark.parametrize(
    ("expression", "bare"),
    [
        ("(kind = 'available_at <= soon'::text)", "(kind = "),
        ('("order" <= $1)', "(order <= $1)"),
        ('("odd name" <= $1)', "(           <= $1)"),
    ],
    ids=["literal-names-nothing", "plain-quoted-word-is-bare", "unplain-quoted-name-is-blanked"],
)
def test_bare_identifiers_leaves_only_names_a_word_pattern_can_read(expression: str, bare: str) -> None:
    assert bare_identifiers(expression).startswith(bare)


def test_multi_table_cte_records_its_tables_without_inferring_executor_order(two_tables: None) -> None:
    with record_lock_order("autocommit cte a->b") as forward, connection.cursor() as cursor:
        cursor.execute(
            'WITH locked_a AS (SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE), '
            'updated_b AS (UPDATE "lock_order_b" SET id = 1 WHERE id IN (SELECT id FROM locked_a) RETURNING id) '
            "SELECT id FROM updated_b"
        )
    with record_lock_order("autocommit cte b->a") as reverse, connection.cursor() as cursor:
        cursor.execute(
            'WITH locked_b AS (SELECT id FROM "lock_order_b" WHERE id = 1 FOR UPDATE), '
            'updated_a AS (UPDATE "lock_order_a" SET id = 1 WHERE id IN (SELECT id FROM locked_b) RETURNING id) '
            "SELECT id FROM updated_a"
        )
    assert [item.tables for item in forward.sequences] == [("lock_order_a", "lock_order_b")]
    assert [item.tables for item in reverse.sequences] == [("lock_order_b", "lock_order_a")]
    assert forward.sequences[0].unordered_groups == (frozenset({"lock_order_a", "lock_order_b"}),)
    assert_consistent_lock_order([*forward.sequences, *reverse.sequences])


def test_autocommit_join_respects_skip_locked(two_tables: None) -> None:
    with record_lock_order("autocommit join") as recorder, connection.cursor() as cursor:
        cursor.execute(
            'SELECT "lock_order_a".id FROM "lock_order_a" '
            'INNER JOIN "lock_order_b" ON ("lock_order_a".id = "lock_order_b".id) '
            'FOR UPDATE OF "lock_order_a" SKIP LOCKED'
        )
        # Single table in FOR UPDATE OF: no multi-table sequence.
        assert recorder.sequences == []
        cursor.execute(
            'SELECT "lock_order_a".id FROM "lock_order_a" '
            'INNER JOIN "lock_order_b" ON ("lock_order_a".id = "lock_order_b".id) '
            "FOR UPDATE SKIP LOCKED"
        )
    assert [(item.tables, item.without_waiting) for item in recorder.sequences] == [
        (("lock_order_a", "lock_order_b"), frozenset({"lock_order_a", "lock_order_b"}))
    ]


def test_set_autocommit_false_transactions_are_recorded(two_tables: None) -> None:
    with record_lock_order("manual autocommit") as recorder:
        transaction.set_autocommit(False)
        try:
            _lock("lock_order_a")
            _lock("lock_order_b")
            transaction.commit()
            _lock("lock_order_b")
            _lock("lock_order_a")
            transaction.rollback()
        finally:
            transaction.set_autocommit(True)
    assert [item.tables for item in recorder.sequences] == [
        ("lock_order_a", "lock_order_b"),
        ("lock_order_b", "lock_order_a"),
    ]
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(recorder.sequences)


def test_raw_begin_commit_transactions_are_recorded_across_savepoints(two_tables: None) -> None:
    with record_lock_order("raw sql tx") as recorder, connection.cursor() as cursor:
        cursor.execute("BEGIN")
        try:
            cursor.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE')
            cursor.execute("SAVEPOINT sp1")
            cursor.execute("ROLLBACK TO SAVEPOINT sp1")
            cursor.execute('SELECT id FROM "lock_order_b" WHERE id = 1 FOR UPDATE')
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        cursor.execute("BEGIN")
        try:
            cursor.execute('SELECT id FROM "lock_order_b" WHERE id = 1 FOR UPDATE')
            cursor.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE')
            cursor.execute("ROLLBACK")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
    assert [item.tables for item in recorder.sequences] == [
        ("lock_order_a", "lock_order_b"),
        ("lock_order_b", "lock_order_a"),
    ]
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(recorder.sequences)


def test_atomic_savepoint_in_manual_transaction_preserves_predecessors(two_tables: None) -> None:
    with record_lock_order("manual") as recorder:
        transaction.set_autocommit(False)
        try:
            with transaction.atomic():
                _lock("lock_order_a")
            _lock("lock_order_b")
            transaction.commit()
        finally:
            transaction.set_autocommit(True)
    assert [item.tables for item in recorder.sequences] == [("lock_order_a", "lock_order_b")]


def test_independent_ctes_cannot_establish_an_order_between_their_targets(two_tables: None) -> None:
    with record_lock_order("siblings") as recorder, connection.cursor() as cursor:
        cursor.execute('WITH a AS (UPDATE "lock_order_a" SET id=1), b AS (UPDATE "lock_order_b" SET id=1) SELECT 1')
    assert_consistent_lock_order(
        [*recorder.sequences, LockSequence(label="other", tables=("lock_order_b", "lock_order_a"))]
    )


def test_a_failed_commit_does_not_merge_locks_into_the_next_transaction(two_tables: None) -> None:
    # A deferred constraint error aborts and ends the transaction at COMMIT time.
    # Its recorded locks must be flushed even though commit() raised.
    with connection.cursor() as cursor:
        cursor.execute(
            'CREATE TABLE "lock_order_deferred" (id integer PRIMARY KEY, '
            'parent_id integer REFERENCES "lock_order_a"(id) DEFERRABLE INITIALLY DEFERRED)'
        )
    try:
        with record_lock_order("deferred") as recorder:
            transaction.set_autocommit(False)
            try:
                _lock("lock_order_a")
                with connection.cursor() as cursor:
                    cursor.execute('INSERT INTO "lock_order_deferred" VALUES (1, 999)')
                with pytest.raises(IntegrityError):
                    transaction.commit()
                # PostgreSQL already ended the aborted transaction; the next statement starts a new one.
                _lock("lock_order_b")
                transaction.commit()
            finally:
                transaction.set_autocommit(True)
        assert recorder.sequences == []
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE "lock_order_deferred"')


@pytest.mark.django_db(transaction=True, databases=["default", "replica"])
@pytest.mark.parametrize("release", [False, True], ids=["rollback", "release"])
def test_savepoint_decides_whether_first_lock_survives(two_tables, release):
    with record_lock_order("nested") as report, transaction.atomic(), connection.cursor() as cursor:
        cursor.execute('SAVEPOINT "Case Sensitive"')
        _lock("lock_order_a")
        cursor.execute('RELEASE "Case Sensitive"' if release else 'ROLLBACK TO "Case Sensitive"')
        # An independent connection witnesses PostgreSQL's lock lifetime.
        with connections["replica"].cursor() as contender:
            query = 'SELECT id FROM "lock_order_a" FOR UPDATE NOWAIT'
            if release:
                with pytest.raises(OperationalError) as blocked:
                    contender.execute(query)
                driver_error = blocked.value.__cause__
                assert (getattr(driver_error, "sqlstate", None) or getattr(driver_error, "pgcode", None)) == "55P03"
            else:
                contender.execute(query)
                assert contender.fetchone() is not None
        _lock("lock_order_b")
        _lock("lock_order_a")
    forward = LockSequence(label="ordinary", tables=("lock_order_a", "lock_order_b"))
    if release:
        assert_consistent_lock_order([forward, *report.sequences])
    else:
        with pytest.raises(AssertionError, match="deadlock"):
            assert_consistent_lock_order([forward, *report.sequences])


def test_rollback_keeps_edges_witnessed_before_release_and_restores_outer_locks(two_tables):
    with record_lock_order("outer") as report, transaction.atomic(), connection.cursor() as cursor:
        _lock("lock_order_a")
        cursor.execute("SAVEPOINT s")
        _lock("lock_order_b")
        cursor.execute("SAVEPOINT s")  # Shadows the first name.
        cursor.execute("RELEASE s")
        cursor.execute("ROLLBACK TO s")
        cursor.execute("ROLLBACK TO s")  # Target still exists.
    assert [seq.tables for seq in report.sequences] == [("lock_order_a", "lock_order_b")]


def test_lock_ledger_accepts_composed_statements_and_the_suppression_probe(two_tables):
    from django.db.backends.postgresql.psycopg_any import sql

    from pytest_obligation.integrations.django.database_faults import suppress_updates_with_trigger

    with record_lock_order("composed") as report, suppress_updates_with_trigger("lock_order_a") as hits:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id FROM {} FOR UPDATE").format(sql.Identifier("lock_order_b")))
            cursor.execute(sql.SQL("UPDATE {} SET id=id").format(sql.Identifier("lock_order_a")))
        assert hits() > 0
    assert [seq.tables for seq in report.sequences] == [("lock_order_b", "lock_order_a")]


@pytest.mark.parametrize(
    ("create", "rollback"),
    [
        ('SAVEPOINT"Case"', 'ROLLBACK TO"Case"'),
        ("SAVEPOINT " + "x" * 63 + "a", "ROLLBACK TO " + "x" * 63 + "b"),
        ('SAVEPOINT "' + "x" * 62 + 'é"', 'ROLLBACK TO "' + "x" * 62 + 'ø"'),
    ],
)
def test_equivalent_savepoint_spellings_preserve_earlier_locks(two_tables, create, rollback):
    with record_lock_order("nested") as report, transaction.atomic(), connection.cursor() as cursor:
        _lock("lock_order_a")
        cursor.execute(create)
        cursor.execute(rollback)
        _lock("lock_order_b")
    assert [seq.tables for seq in report.sequences] == [("lock_order_a", "lock_order_b")]


def test_pg_locks_mode_ignores_plain_reads_and_catches_lock_table_for_share_and_unquoted_sql(
    two_tables: None,
) -> None:
    with record_lock_order("pg_locks basic", mode="pg_locks") as recorder:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT id FROM lock_order_a WHERE id = 1")
            cursor.execute("SELECT id FROM lock_order_b WHERE id = 1")
        assert recorder.sequences == []

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("LOCK TABLE lock_order_a IN EXCLUSIVE MODE")
            cursor.execute("SELECT id FROM lock_order_b WHERE id = 1 FOR SHARE")

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT id FROM lock_order_b WHERE id = 1 FOR UPDATE")
            cursor.execute("SELECT id FROM lock_order_a WHERE id = 1 FOR UPDATE")

    assert [seq.tables for seq in recorder.sequences] == [
        ("lock_order_a", "lock_order_b"),
        ("lock_order_b", "lock_order_a"),
    ]
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(recorder.sequences)


def test_pg_locks_mode_catches_triggers_functions_and_fk_parent_locks(two_tables: None) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            'CREATE TABLE "lock_order_child" (id integer PRIMARY KEY, '
            'parent_id integer NOT NULL REFERENCES "lock_order_b"(id))'
        )
        cursor.execute('CREATE TABLE "lock_order_trigger_src" (id integer PRIMARY KEY)')
        cursor.execute('INSERT INTO "lock_order_trigger_src" VALUES (1)')
        cursor.execute(
            "CREATE OR REPLACE FUNCTION lock_order_test_lock_a_fn() RETURNS void LANGUAGE sql AS "
            "$$ UPDATE lock_order_a SET id = 1 WHERE id = 1 $$"
        )
        cursor.execute(
            "CREATE OR REPLACE FUNCTION lock_order_test_lock_b_fn() RETURNS void LANGUAGE sql AS "
            "$$ UPDATE lock_order_b SET id = 1 WHERE id = 1 $$"
        )
        cursor.execute(
            "CREATE OR REPLACE FUNCTION lock_order_test_touch_b_trigger() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN UPDATE lock_order_b SET id = 1 WHERE id = 1; RETURN NEW; END $$"
        )
        cursor.execute(
            'CREATE TRIGGER touch_b AFTER UPDATE ON "lock_order_trigger_src" '
            "FOR EACH ROW EXECUTE FUNCTION lock_order_test_touch_b_trigger()"
        )
    try:
        with record_lock_order("fn order", mode="pg_locks") as fn_rec, transaction.atomic(), connection.cursor() as cur:
            cur.execute("SELECT lock_order_test_lock_a_fn()")
            cur.execute("SELECT lock_order_test_lock_b_fn()")
        assert [seq.tables for seq in fn_rec.sequences] == [("lock_order_a", "lock_order_b")]

        with (
            record_lock_order("trigger order", mode="pg_locks") as trig_rec,
            transaction.atomic(),
            connection.cursor() as cur,
        ):
            _lock("lock_order_a")
            cur.execute('UPDATE "lock_order_trigger_src" SET id = 1 WHERE id = 1')
        assert trig_rec.sequences[0].tables[0] == "lock_order_a"
        assert "lock_order_b" in trig_rec.sequences[0].tables[1:]
        with pytest.raises(AssertionError, match="deadlock"):
            assert_consistent_lock_order(
                [*trig_rec.sequences, LockSequence(label="reverse", tables=("lock_order_b", "lock_order_a"))]
            )

        with record_lock_order("fk order", mode="pg_locks") as fk_rec, transaction.atomic(), connection.cursor() as cur:
            _lock("lock_order_a")
            cur.execute('INSERT INTO "lock_order_child" (id, parent_id) VALUES (1, 1)')
        assert fk_rec.sequences[0].tables[0] == "lock_order_a"
        assert "lock_order_b" in fk_rec.sequences[0].tables[1:]
        with pytest.raises(AssertionError, match="deadlock"):
            assert_consistent_lock_order(
                [*fk_rec.sequences, LockSequence(label="reverse", tables=("lock_order_b", "lock_order_a"))]
            )
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS "lock_order_child", "lock_order_trigger_src"')
            cursor.execute(
                "DROP FUNCTION IF EXISTS lock_order_test_lock_a_fn(), "
                "lock_order_test_lock_b_fn(), lock_order_test_touch_b_trigger()"
            )


def test_pg_locks_mode_preserves_skip_locked_and_savepoint_rollback(two_tables: None) -> None:
    with connection.cursor() as cursor:
        cursor.execute('CREATE TABLE "lock_order_c" (id integer PRIMARY KEY)')
        cursor.execute('INSERT INTO "lock_order_c" VALUES (1)')
    try:
        with record_lock_order("skip locked", mode="pg_locks") as skip_rec, transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE SKIP LOCKED')
                cursor.execute('SELECT id FROM "lock_order_b" WHERE id = 1 FOR UPDATE')
        assert [(s.tables, s.without_waiting) for s in skip_rec.sequences] == [
            (("lock_order_a", "lock_order_b"), frozenset({"lock_order_a"}))
        ]

        with record_lock_order("savepoint", mode="pg_locks") as sp_rec, transaction.atomic():
            with connection.cursor() as cursor:
                _lock("lock_order_a")
                cursor.execute("SAVEPOINT sp1")
                _lock("lock_order_b")
                cursor.execute("ROLLBACK TO SAVEPOINT sp1")
                _lock("lock_order_c")
        assert [s.tables for s in sp_rec.sequences] == [
            ("lock_order_a", "lock_order_b"),
            ("lock_order_a", "lock_order_c"),
        ]
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS "lock_order_c"')


def test_lock_order_pg_locks_fixture_records_consistent_order(
    two_tables: None, lock_order_pg_locks: LockOrderRecorder
) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("LOCK TABLE lock_order_a IN EXCLUSIVE MODE")
        cursor.execute("SELECT id FROM lock_order_b WHERE id = 1 FOR SHARE")
    assert [seq.tables for seq in lock_order_pg_locks.sequences] == [("lock_order_a", "lock_order_b")]


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT id FROM lock_order_a FOR UPDATE SKIP LOCKED",
        "SELECT id FROM lock_order_a FOR SHARE NOWAIT",
        "LOCK TABLE lock_order_a IN EXCLUSIVE MODE NOWAIT",
    ],
)
def test_pg_locks_unquoted_non_waiting_statements(two_tables: None, statement: str) -> None:
    with record_lock_order("nonwaiting", mode="pg_locks") as recorder, transaction.atomic(), connection.cursor() as cur:
        _lock("lock_order_b")
        cur.execute(statement)
    assert_consistent_lock_order(
        [*recorder.sequences, LockSequence(label="reverse", tables=("lock_order_a", "lock_order_b"))]
    )
    assert recorder.sequences[0].without_waiting == {"lock_order_a"}


def test_pg_locks_unquoted_waiting_dml_clears_skip_locked_exemption(two_tables: None) -> None:
    with record_lock_order("upgrade", mode="pg_locks") as recorder, transaction.atomic(), connection.cursor() as cur:
        _lock("lock_order_b")
        cur.execute("SELECT id FROM lock_order_a WHERE id = 1 FOR UPDATE SKIP LOCKED")
        cur.execute("UPDATE lock_order_a SET id = 1 WHERE id = 1")
    assert recorder.sequences[0].without_waiting == frozenset()
    with pytest.raises(AssertionError, match="deadlock"):
        assert_consistent_lock_order(
            [*recorder.sequences, LockSequence(label="reverse", tables=("lock_order_a", "lock_order_b"))]
        )


def test_pg_locks_distinguishes_same_named_tables_in_two_schemas(two_tables: None) -> None:
    with connection.cursor() as cur:
        cur.execute("CREATE SCHEMA lock_order_other")
        try:
            cur.execute("CREATE TABLE lock_order_other.lock_order_a (id int PRIMARY KEY)")
            cur.execute("INSERT INTO lock_order_other.lock_order_a VALUES (1)")
            with record_lock_order("qualified", mode="pg_locks") as recorder, transaction.atomic():
                cur.execute("LOCK TABLE public.lock_order_a")
                cur.execute("LOCK TABLE lock_order_other.lock_order_a")
            assert [seq.tables for seq in recorder.sequences] == [("lock_order_a", "lock_order_other.lock_order_a")]

            for non_waiting_sql in (
                "LOCK TABLE lock_order_other.lock_order_a IN EXCLUSIVE MODE NOWAIT",
                "SELECT id FROM lock_order_other.lock_order_a WHERE id = 1 FOR UPDATE SKIP LOCKED",
            ):
                with record_lock_order("qualified-nowait", mode="pg_locks") as non_waiting, transaction.atomic():
                    cur.execute("LOCK TABLE public.lock_order_a")
                    cur.execute(non_waiting_sql)
                assert non_waiting.sequences[0].without_waiting == {"lock_order_other.lock_order_a"}

            with record_lock_order("qualified-upgrade", mode="pg_locks") as upgraded, transaction.atomic():
                cur.execute("LOCK TABLE public.lock_order_a")
                cur.execute("SELECT id FROM lock_order_other.lock_order_a WHERE id = 1 FOR UPDATE SKIP LOCKED")
                cur.execute("UPDATE lock_order_other.lock_order_a SET id = 1 WHERE id = 1")
            assert upgraded.sequences[0].without_waiting == frozenset()
        finally:
            cur.execute("DROP SCHEMA lock_order_other CASCADE")


def test_pg_locks_and_sql_modes_agree_on_mixed_case_public_table_identity(two_tables: None) -> None:
    with connection.cursor() as cur:
        cur.execute('CREATE TABLE "LockOrderMixed" (id integer PRIMARY KEY)')
        cur.execute('INSERT INTO "LockOrderMixed" VALUES (1)')
        try:
            with record_lock_order("sql-mode", mode="sql") as sql_rec, transaction.atomic():
                cur.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE')
                cur.execute('SELECT id FROM "LockOrderMixed" WHERE id = 1 FOR UPDATE')
            with record_lock_order("pg-locks-mode", mode="pg_locks") as pg_rec, transaction.atomic():
                cur.execute('SELECT id FROM "LockOrderMixed" WHERE id = 1 FOR UPDATE')
                cur.execute('SELECT id FROM "lock_order_a" WHERE id = 1 FOR UPDATE')
            assert [seq.tables for seq in sql_rec.sequences] == [("lock_order_a", "LockOrderMixed")]
            assert [seq.tables for seq in pg_rec.sequences] == [("LockOrderMixed", "lock_order_a")]
            with pytest.raises(AssertionError, match="deadlock"):
                assert_consistent_lock_order([*sql_rec.sequences, *pg_rec.sequences])
        finally:
            cur.execute('DROP TABLE IF EXISTS "LockOrderMixed"')
