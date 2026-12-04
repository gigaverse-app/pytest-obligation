"""
The Django worker killer's commit observer: what it counts as a commit, and what it leaves to its owner.

A commit counted where none happened, or missed where one did, moves every
crash history's boundaries. And an observer that begins or ends a transaction
it does not own changes what the code under test does: a rollback that no
longer rolls back proves nothing about the handoff being rolled back.
"""

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.db import connection, transaction

from pytest_obligation.crash_histories import HandoffHistory, crash_histories
from pytest_obligation.integrations.django import lifecycle_references as ref
from pytest_obligation.integrations.django.commits import django_worker_killer
from pytest_obligation.integrations.django.writes import leading_keyword
from pytest_obligation.worker_death import WorkerDied

pytestmark = pytest.mark.django_db(transaction=True)
Status = ref.Status


@pytest.fixture(autouse=True)
def attempt_table() -> Iterator[None]:
    with ref.lifecycle_attempt_table():
        yield


def _running() -> int:
    return ref.LifecycleAttempt.objects.create(status=Status.RUNNING).pk


def _status(pk: int) -> str:
    return ref.LifecycleAttempt.objects.get(pk=pk).status


@pytest.mark.parametrize("manual", [False, True], ids=["atomic", "manual-transaction"])
def test_observing_a_read_preserves_the_callers_rollback(manual: bool) -> None:
    pk = _running()

    def write_then_read() -> None:
        ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)
        assert _status(pk) == Status.COMPLETE

    with django_worker_killer(None) as worker:
        if manual:
            transaction.set_autocommit(False)
            try:
                write_then_read()
            finally:
                transaction.rollback()
                transaction.set_autocommit(True)
        else:
            with transaction.atomic():
                write_then_read()
                transaction.set_rollback(True)
    assert _status(pk) == Status.RUNNING
    assert worker.commits == 0


@pytest.mark.parametrize("commit", [False, True], ids=["rollback", "commit"])
@pytest.mark.parametrize("crash_after", [None, 1], ids=["count", "kill"])
def test_a_transaction_the_sql_manages_keeps_its_own_boundary(commit: bool, crash_after: int | None) -> None:
    # A raw BEGIN does not update Django's flags: only the server knows a transaction is open.
    pk = _running()
    with django_worker_killer(crash_after) as worker:
        try:
            with connection.cursor() as cursor:
                cursor.execute("BEGIN")
                try:
                    ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)
                    assert _status(pk) == Status.COMPLETE
                finally:
                    cursor.execute("COMMIT" if commit else "ROLLBACK")
        except WorkerDied:
            assert commit and crash_after == 1
    assert _status(pk) == (Status.COMPLETE if commit else Status.RUNNING)
    assert worker.commits == int(commit)
    assert worker.dead == (commit and crash_after == 1)


@pytest.mark.parametrize("prefix", ["SELECT ", "SELECT(", "/* outer /* inner */ outer */ SELECT "])
def test_a_function_write_counts_however_the_sql_is_spelled(prefix: str) -> None:
    pk = _running()
    suffix = ")" if prefix.endswith("(") else ""
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute(f"{prefix}{ref.FAIL_ATTEMPT_FUNCTION}(%s){suffix}", [pk])
    assert _status(pk) == Status.RETRYABLE_FAILED
    assert worker.commits == 1


@pytest.mark.parametrize(
    ("sql", "keyword"),
    [
        ("/* /* */ */ UPDATE t SET a = 1", "UPDATE"),
        ("/* unterminated /* SELECT 1 */", ""),
        ("-- a comment\n(SELECT 1)", "SELECT"),
        ("select(1)", "SELECT"),
        ("", ""),
    ],
)
def test_the_leading_keyword_reads_what_postgresql_reads(sql: str, keyword: str) -> None:
    assert leading_keyword(sql) == keyword


def test_literal_liveness_check_skips_transaction_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    from pytest_obligation.integrations.django import writes

    probed: list[str] = []
    original_run = writes._run

    def spy_run(database: Any, sql: str, **kwargs: Any) -> Any:
        probed.append(sql)
        return original_run(database, sql, **kwargs)

    monkeypatch.setattr(writes, "_run", spy_run)
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)
    assert probed == []
    assert worker.commits == 0


def test_read_probe_batches_on_supported_psycopg3_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    from django.db.backends.postgresql.psycopg_any import is_psycopg3

    if not is_psycopg3:
        pytest.skip("psycopg2 uses the serial transaction probe")
    from psycopg import Pipeline

    if not Pipeline.is_supported():
        pytest.skip("libpq does not support pipelines")

    pk = _running()
    raw = connection.connection
    pipelines = []
    original = raw.pipeline

    def counted():
        pipelines.append(1)
        return original()

    monkeypatch.setattr(raw, "pipeline", counted)
    with django_worker_killer(None) as worker:
        assert _status(pk) == Status.RUNNING
        assert ref.LifecycleAttempt.objects.filter(pk=pk).count() == 1
    assert len(pipelines) == 2
    assert worker.commits == 0


def test_autocommit_dml_probe_batches_on_supported_psycopg3_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    from django.db import IntegrityError
    from django.db.backends.postgresql.psycopg_any import is_psycopg3

    if not is_psycopg3:
        pytest.skip("psycopg2 uses the serial transaction probe")
    from psycopg import Pipeline

    if not Pipeline.is_supported():
        pytest.skip("libpq does not support pipelines")

    pk = _running()
    raw = connection.connection
    pipelines = []
    original = raw.pipeline

    def counted():
        pipelines.append(1)
        return original()

    monkeypatch.setattr(raw, "pipeline", counted)
    table = ref.LifecycleAttempt._meta.db_table
    with django_worker_killer(None) as worker:
        created = ref.LifecycleAttempt.objects.create(status=Status.RUNNING)
        updated = ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)
        no_op = ref.LifecycleAttempt.objects.filter(pk=pk, status="no such status").update(status=Status.RUNNING)
        with pytest.raises(IntegrityError), connection.cursor() as cursor:
            cursor.execute(f"INSERT INTO {table} (id, status) VALUES (%s, %s)", [pk, Status.RUNNING])
        deleted, _ = ref.LifecycleAttempt.objects.filter(pk=created.pk).delete()
    assert updated == 1
    assert no_op == 0
    assert deleted == 1
    assert _status(pk) == Status.COMPLETE
    # create, update, zero-row update, failing insert, delete (each single statement batches into 1 pipeline)
    assert len(pipelines) >= 5
    # create + update + delete = 3 committed writes; zero-row update and rolled-back insert do not count
    assert worker.commits == 3
    with pytest.raises(WorkerDied), django_worker_killer(1) as killed:
        ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.RUNNING)
    assert killed.dead
    assert killed.commits == 1
    assert _status(pk) == Status.RUNNING


@pytest.mark.parametrize("command", ["UPDATE", "DELETE"])
def test_a_function_write_in_a_zero_row_statement_counts_as_a_commit(command: str) -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    statement = f"UPDATE {table} SET status = status" if command == "UPDATE" else f"DELETE FROM {table}"
    # The predicate calls a writing function, then rejects the row: PostgreSQL reports
    # UPDATE 0 / DELETE 0 although the function wrote.
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute(
            f"{statement} WHERE id = %s AND {ref.FAIL_ATTEMPT_FUNCTION}(id)::text = 'never matches void'", [pk]
        )
        assert cursor.rowcount == 0
    assert _status(pk) == Status.RETRYABLE_FAILED
    assert worker.commits == 1


@pytest.mark.parametrize("command", ["UPDATE", "DELETE"])
def test_a_zero_row_statement_that_wrote_nothing_is_not_a_commit(command: str) -> None:
    # The negative direction: wrapping in a transaction must not turn a no-op into a boundary.
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    statement = f"UPDATE {table} SET status = 'complete'" if command == "UPDATE" else f"DELETE FROM {table}"
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute(f"{statement} WHERE id = %s AND status = 'no such status'", [pk])
        assert cursor.rowcount == 0
    assert _status(pk) == Status.RUNNING
    assert worker.commits == 0


def test_a_dead_workers_session_is_closed_when_a_history_is_rejected_while_it_is_dead() -> None:
    # A history that fails its own validation raises out of the worker's context; the dead
    # session must still end, or its advisory locks and settings leak into the next test.
    pk = _running()
    session = connection.connection
    assert session is not None
    try:
        with pytest.raises(AssertionError, match="invalid history"), django_worker_killer(1):
            try:
                ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)
            except WorkerDied:
                raise AssertionError("invalid history") from None
        assert session.closed
    finally:
        connection.close()


def test_a_write_in_a_do_block_counts_as_a_commit() -> None:
    # DO reports "DO" whatever its body wrote, and may run inside a transaction block, so it is wrapped.
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute(f"DO $$ BEGIN UPDATE {table} SET status = 'complete' WHERE id = {pk}; END $$")
    assert _status(pk) == Status.COMPLETE
    assert worker.commits == 1


def test_a_do_block_that_commits_itself_runs_unchanged_and_counts() -> None:
    # A DO block may COMMIT, which it cannot do inside a transaction block: it runs as written, and counts.
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute(
            f"DO $$ BEGIN UPDATE {table} SET status = 'retryable_failed' WHERE id = {pk}; COMMIT; "
            f"UPDATE {table} SET status = 'complete' WHERE id = {pk}; END $$"
        )
    assert _status(pk) == Status.COMPLETE
    assert worker.commits == 1


def test_a_do_block_counts_as_a_commit_even_when_it_wrote_nothing() -> None:
    # Unwrapped, a DO's writes cannot be seen, so it is counted conservatively: one crash point too many,
    # never one missed.
    pk = _running()
    with django_worker_killer(None) as worker, connection.cursor() as cursor:
        cursor.execute("DO $$ BEGIN PERFORM 1; END $$")
    assert _status(pk) == Status.RUNNING
    assert worker.commits == 1


def test_a_do_block_inside_the_callers_transaction_is_not_a_commit() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with django_worker_killer(None) as worker:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(f"DO $$ BEGIN UPDATE {table} SET status = 'complete' WHERE id = {pk}; END $$")
        assert worker.commits == 1  # the atomic block's own COMMIT, not the DO
    assert _status(pk) == Status.COMPLETE


@contextmanager
def _procedure(signature: str, definition: str) -> Iterator[None]:
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE PROCEDURE {signature} {definition}")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP PROCEDURE {signature}")


def test_a_write_in_a_called_procedure_counts_as_a_commit() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with _procedure(
        "due_work_harness_complete(attempt_id bigint)",
        f"LANGUAGE sql AS $$ UPDATE {table} SET status = 'complete' WHERE id = attempt_id $$",
    ):
        with django_worker_killer(None) as worker, connection.cursor() as cursor:
            cursor.execute("/* leading comment */ CALL public.due_work_harness_complete(%s)", [pk])
        assert _status(pk) == Status.COMPLETE
        assert worker.commits == 1


def test_a_read_only_called_procedure_does_not_count_as_a_commit() -> None:
    pk = _running()
    with _procedure(
        "due_work_harness_double(IN value integer, OUT doubled integer)",
        "LANGUAGE plpgsql AS $$ BEGIN doubled := value * 2; END $$",
    ):
        with django_worker_killer(None) as worker, connection.cursor() as cursor:
            cursor.execute("CALL due_work_harness_double(%s, NULL)", [21])
            row = cursor.fetchone()
        assert row == (42,)
        assert _status(pk) == Status.RUNNING
        assert worker.commits == 0


def test_a_self_committing_called_procedure_counts_as_a_commit() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with _procedure(
        "due_work_harness_two_step(attempt_id bigint)",
        f"LANGUAGE plpgsql AS $$ BEGIN UPDATE {table} SET status = 'retryable_failed' WHERE id = attempt_id; "
        f"COMMIT; UPDATE {table} SET status = 'complete' WHERE id = attempt_id; END $$",
    ):
        with django_worker_killer(None) as worker, connection.cursor() as cursor:
            cursor.execute("CALL due_work_harness_two_step(%s)", [pk])
        assert _status(pk) == Status.COMPLETE
        assert worker.commits == 1


def test_a_self_committing_read_only_called_procedure_does_not_count_as_a_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pytest_obligation.integrations.django import writes

    pk = _running()
    xmax_reads: list[int] = []
    original_run = writes._run

    def record_xmax(database: Any, sql: str, **kwargs: Any) -> Any:
        result = original_run(database, sql, **kwargs)
        if "pg_snapshot_xmax" in sql and result is not None:
            xmax_reads.append(int(result[0]))
        return result

    monkeypatch.setattr(writes, "_run", record_xmax)
    with _procedure(
        "due_work_harness_noop_commit()",
        "LANGUAGE plpgsql AS $$ BEGIN PERFORM 1; COMMIT; PERFORM 2; END $$",
    ):
        with django_worker_killer(None) as worker, connection.cursor() as cursor:
            cursor.execute("CALL due_work_harness_noop_commit()")
        assert _status(pk) == Status.RUNNING
        # pg_snapshot_xmax is cluster-wide, so a concurrent xdist worker may advance it;
        # the unwrapped observer must count iff xmax changed.
        assert len(xmax_reads) == 2
        assert worker.commits == int(xmax_reads[1] != xmax_reads[0])

    # Deterministically verify the unchanged-xmax branch without cluster-wide xdist interference.
    monkeypatch.setattr(writes, "_run", lambda _db, _sql, **_kwargs: (42,))
    _, committed = writes._execute_unwrapped_call(
        object(), lambda *_args: "ok", "CALL due_work_harness_noop_commit()", None, False, {}
    )
    assert committed is False


def test_a_called_procedure_inside_the_callers_transaction_is_not_a_separate_commit() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with _procedure(
        "due_work_harness_in_tx(attempt_id bigint)",
        f"LANGUAGE sql AS $$ UPDATE {table} SET status = 'complete' WHERE id = attempt_id $$",
    ):
        with django_worker_killer(None) as worker:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("CALL due_work_harness_in_tx(%s)", [pk])
            assert worker.commits == 1
        assert _status(pk) == Status.COMPLETE


def test_killing_on_a_called_procedure_commits_its_write_then_kills_the_worker() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with _procedure(
        "due_work_harness_kill_after(attempt_id bigint)",
        f"LANGUAGE sql AS $$ UPDATE {table} SET status = 'complete' WHERE id = attempt_id $$",
    ):
        with pytest.raises(WorkerDied), django_worker_killer(1), connection.cursor() as cursor:
            cursor.execute("CALL due_work_harness_kill_after(%s)", [pk])
        assert _status(pk) == Status.COMPLETE


def _executor_threads() -> set[threading.Thread]:
    return {thread for thread in threading.enumerate() if thread.name.startswith("ThreadPoolExecutor")}


@pytest.mark.parametrize(
    "transition",
    [ref.fail_attempt_through_async_to_sync, ref.fail_attempt_through_async_to_sync_collecting_on_the_way_out],
    ids=["unwinding-quietly", "collected-while-unwinding"],
)
def test_a_crash_history_through_async_to_sync_leaves_no_executor_thread_behind(
    transition: Callable[[int], Any],
) -> None:
    # The history catches each death it injects; what the death's traceback held must go with the dead worker,
    # even when a young collection ran while it unwound and promoted the cycle out of generation 0.
    before = _executor_threads()
    history = HandoffHistory(name="retryable failure", arrange=_running, transition=transition, observe=_status)
    crash_histories(ref.RETRY_DELIVERY, history)
    for thread in _executor_threads() - before:
        thread.join(timeout=5)  # a released executor's thread exits on its own, promptly
    assert _executor_threads() <= before


def test_autocommit_view_that_writes_is_a_crash_boundary() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f"CREATE FUNCTION pg_temp.mark_complete() RETURNS int LANGUAGE sql AS "
            f"$$ UPDATE {table} SET status = 'complete' WHERE id = {pk} RETURNING 1 $$"
        )
        cursor.execute("CREATE TEMP VIEW observed_update AS SELECT pg_temp.mark_complete() AS n")
        with django_worker_killer(None) as worker:
            cursor.execute("SELECT n FROM observed_update")
            assert cursor.fetchone() == (1,)
    assert _status(pk) == Status.COMPLETE
    assert worker.commits == 1


def test_autocommit_subquery_view_that_writes_is_a_crash_boundary() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f"CREATE FUNCTION pg_temp.mark_complete_subquery() RETURNS int LANGUAGE sql AS "
            f"$$ UPDATE {table} SET status = 'complete' WHERE id = {pk} RETURNING {pk} $$"
        )
        cursor.execute("CREATE TEMP VIEW observed_subquery_update AS SELECT pg_temp.mark_complete_subquery() AS n")
        with django_worker_killer(None) as worker:
            cursor.execute(f"SELECT id FROM {table} WHERE id IN (SELECT n FROM observed_subquery_update)")
            assert cursor.fetchone() == (pk,)
    assert _status(pk) == Status.COMPLETE
    assert worker.commits == 1


def test_replacing_a_previously_read_table_with_a_writing_view_keeps_the_crash_point() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE observer_relation (n int)")
        cursor.execute("INSERT INTO observer_relation VALUES (0)")
        cursor.execute("CREATE TEMP TABLE recorded_receipt (n int)")

        def replace_table() -> None:
            try:
                with transaction.atomic(), connection.cursor() as ddl:
                    ddl.execute("ALTER TABLE observer_relation RENAME TO observer_original")
                    ddl.execute(
                        "CREATE FUNCTION observer_receipt() RETURNS int LANGUAGE plpgsql AS "
                        "$$ BEGIN INSERT INTO recorded_receipt VALUES (1); RETURN 1; END $$"
                    )
                    ddl.execute("CREATE VIEW observer_relation AS SELECT observer_receipt() AS n")
            finally:
                connections.close_all()

        try:
            with ThreadPoolExecutor(1) as pool, django_worker_killer(None) as worker:
                cursor.execute("SELECT n FROM observer_relation")
                assert cursor.fetchone() == (0,)
                pool.submit(replace_table).result(timeout=10)
                cursor.execute("SELECT n FROM observer_relation")
                assert cursor.fetchone() == (1,)
            cursor.execute("SELECT count(*) FROM recorded_receipt")
            assert cursor.fetchone() == (1,)
            assert worker.commits == 1
        finally:
            cursor.execute("DROP FUNCTION IF EXISTS observer_receipt() CASCADE")
            cursor.execute("DROP TABLE IF EXISTS observer_original, observer_relation")


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_multi_alias_worker_killer_counts_commits_and_fences_all_watched_aliases() -> None:
    from django.db import connections

    pk = _running()
    replica_callbacks: list[str] = []

    with django_worker_killer(None, aliases=("default", "replica")) as worker:
        assert worker.aliases == ("default", "replica")
        ref.LifecycleAttempt.objects.using("default").filter(pk=pk).update(status=Status.RETRYABLE_FAILED)
        with transaction.atomic(using="replica"):
            ref.LifecycleAttempt.objects.using("replica").filter(pk=pk).update(status=Status.COMPLETE)
    assert worker.commits == 2
    assert worker.unobserved_commits == []
    assert _status(pk) == Status.COMPLETE

    # Dying after commit 1 on default must fence writes on replica and clear replica's on_commit hooks.
    ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.RUNNING)
    with pytest.raises(WorkerDied), django_worker_killer(1, aliases=("default", "replica")) as killed:
        with transaction.atomic(using="replica"):
            transaction.on_commit(lambda: replica_callbacks.append("ran"), using="replica")
            ref.LifecycleAttempt.objects.using("default").filter(pk=pk).update(status=Status.RETRYABLE_FAILED)
            ref.LifecycleAttempt.objects.using("replica").filter(pk=pk).update(status=Status.COMPLETE)
    assert killed.dead
    assert killed.commits == 1
    assert replica_callbacks == []
    assert connections["default"].connection is None
    assert connections["replica"].connection is None
    assert _status(pk) == Status.RETRYABLE_FAILED


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_unobserved_commits_on_unwatched_alias_and_background_thread_are_detected() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    from pytest_obligation.models import ObligationContractDesignError

    pk = _running()

    # Rolled-back write on an unwatched alias is not a commit and produces no false positive.
    with django_worker_killer(None, fail_on_unobserved=True) as clean_worker:
        with transaction.atomic(using="replica"):
            ref.LifecycleAttempt.objects.using("replica").filter(pk=pk).update(status=Status.COMPLETE)
            transaction.set_rollback(True, using="replica")
    assert clean_worker.unobserved_commits == []
    assert _status(pk) == Status.RUNNING

    # Committed write on an unwatched alias is recorded and rejected under fail_on_unobserved=True.
    with django_worker_killer(None) as alias_worker:
        ref.LifecycleAttempt.objects.using("replica").filter(pk=pk).update(status=Status.COMPLETE)
    assert len(alias_worker.unobserved_commits) == 1
    assert alias_worker.unobserved_commits[0].alias == "replica"

    with pytest.raises(AssertionError, match=r"unobserved database commits.*replica.*database_aliases"):
        with django_worker_killer(None, fail_on_unobserved=True):
            with transaction.atomic(using="replica"):
                ref.LifecycleAttempt.objects.using("replica").filter(pk=pk).update(status=Status.RUNNING)

    # Committed write on a background thread is recorded and rejected under fail_on_unobserved=True.
    def write_in_thread() -> None:
        try:
            ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)
        finally:
            connections.close_all()

    with pytest.raises(AssertionError, match=r"unobserved database commits.*default"):
        with ThreadPoolExecutor(1) as pool, django_worker_killer(None, fail_on_unobserved=True):
            pool.submit(write_in_thread).result(timeout=10)

    # Design errors for invalid aliases.
    from pytest_obligation.integrations.django import django_host

    with pytest.raises(ObligationContractDesignError, match="at least one database alias"):
        django_host(production_packages={"myapp"}, database_aliases=())
    with pytest.raises(ObligationContractDesignError, match="at least one database alias"):
        with django_worker_killer(None, aliases=()):
            pass
    with pytest.raises(ObligationContractDesignError, match="unconfigured database aliases"):
        with django_worker_killer(None, aliases=("missing_alias",)):
            pass


def test_unobserved_statement_detail_handles_non_postgresql_cursors() -> None:
    from types import SimpleNamespace

    from pytest_obligation.integrations.django.commits import _unobserved_statement_detail

    # Non-PostgreSQL cursors (such as sqlite3) do not expose psycopg's .info or .statusmessage.
    sqlite_autocommit: Any = SimpleNamespace(
        db=SimpleNamespace(vendor="sqlite", get_autocommit=lambda: True),
        rowcount=1,
    )
    assert _unobserved_statement_detail(sqlite_autocommit, "INSERT INTO items VALUES (1)") == "INSERT ?"
    assert _unobserved_statement_detail(sqlite_autocommit, "SELECT 1") is None

    sqlite_in_tx: Any = SimpleNamespace(
        db=SimpleNamespace(vendor="sqlite", get_autocommit=lambda: False),
        rowcount=1,
    )
    assert _unobserved_statement_detail(sqlite_in_tx, "INSERT INTO items VALUES (1)") is None


def test_django_worker_killer_records_sql_and_call_site_provenance() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table
    with django_worker_killer(None) as worker:
        # Rolled-back transaction writes must not bleed into the next commit's provenance.
        with transaction.atomic():
            ref.LifecycleAttempt.objects.create(status=Status.RUNNING)
            transaction.set_rollback(True)
        # Autocommit UPDATE
        ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)
        # Explicit transaction COMMIT
        with transaction.atomic():
            ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.RUNNING)
            ref.LifecycleAttempt.objects.create(status=Status.COMPLETE)
        # SQL function write in autocommit
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {ref.FAIL_ATTEMPT_FUNCTION}(%s)", [pk])
    assert worker.commits == 3
    assert f"UPDATE {table}" in worker.commit_provenance[1]
    assert "test_django_worker_killer_records_sql_and_call_site_provenance" in worker.commit_provenance[1]
    assert f"UPDATE {table}, INSERT {table}" in worker.commit_provenance[2]
    assert f"SELECT {ref.FAIL_ATTEMPT_FUNCTION}(...)" in worker.commit_provenance[3]


def test_rolled_back_savepoint_does_not_leak_into_commit_provenance() -> None:
    pk = _running()
    table = ref.LifecycleAttempt._meta.db_table

    def aborted_savepoint_write() -> None:
        ref.LifecycleAttempt.objects.create(status=Status.RUNNING)

    def surviving_outer_write() -> None:
        ref.LifecycleAttempt.objects.filter(pk=pk).update(status=Status.COMPLETE)

    with django_worker_killer(None) as worker:
        with transaction.atomic():
            with transaction.atomic():
                aborted_savepoint_write()
                transaction.set_rollback(True)
            surviving_outer_write()
    assert worker.commits == 1
    provenance = worker.commit_provenance[1]
    assert f"UPDATE {table}" in provenance
    assert f"INSERT {table}" not in provenance
    assert "in surviving_outer_write" in provenance
    assert "aborted_savepoint_write" not in provenance


def test_django_histories_diverged_reports_commit_provenance() -> None:
    from pytest_obligation.crash_histories import HistoriesDiverged, assert_crash_at_every_commit_converges
    from pytest_obligation.host import hosted
    from pytest_obligation.integrations.django import django_host

    table = ref.LifecycleAttempt._meta.db_table

    def observe(pk: int) -> tuple[str, tuple[str, ...]]:
        attempt = ref.LifecycleAttempt.objects.get(pk=pk)
        return (attempt.status, tuple(attempt.successors.order_by("pk").values_list("status", flat=True)))

    history = HandoffHistory(
        name="split failure",
        arrange=_running,
        transition=ref.fail_attempt_with_split_handoff,
        observe=observe,
    )
    with hosted(django_host(production_packages={ref.__name__})), pytest.raises(HistoriesDiverged) as error:
        assert_crash_at_every_commit_converges(ref.RETRY_DELIVERY, history)
    message = str(error.value)
    assert "'worker died after commit 1': ('retryable_failed', ())" in message
    assert "Boundary provenance:" in message
    assert f"worker died after commit 1: UPDATE {table} at {ref.__name__}:" in message
    assert "in classify_retryable_failure" in message
