"""
Adversarial PostgreSQL MVCC and concurrent-edit probes for Django durability paths.

Two classes of concurrency bugs look completely healthy in single-connection tests:

* **READ COMMITTED lock-wait snapshot races** (:func:`probe_lock_wait_freshness`):
  a single SQL statement (such as a fused multi-table ``WITH`` CTE) acquires a
  row lock on table X and reads related rows in table Y under its original
  statement snapshot. If another transaction holds the lock on X, inserts or
  updates Y, and commits while the waiter is blocked on X, PostgreSQL re-checks
  X via ``EvalPlanQual`` but the CTE scan on Y still sees the pre-commit
  snapshot. This probe deterministically confirms via ``pg_blocking_pids()``
  that the waiter is blocked on the holder before committing, with no sleeps
  guessing at timing.
* **In-flight concurrent column edits** (:func:`probe_concurrent_column_edit`):
  a worker loads a model instance, crosses an external I/O seam, and settles
  using a stale in-memory object (for example ``save()`` without
  ``update_fields``, or passing pre-I/O fields to a post-I/O hook). This probe
  commits a real change on a second PostgreSQL connection at the declared seam
  so lost updates and stale-object hooks are caught deterministically.
* **Deterministic two-connection SQL interleaving**
  (:func:`interleave_at_sql_boundary`, :func:`django_sql_interleaver`):
  pauses a first operation right before or after a matching SQL statement while
  a second operation runs on a real second PostgreSQL connection. Uses
  ``pg_blocking_pids()`` so a properly locking first operation resumes
  immediately once PostgreSQL confirms the second connection is blocked on it,
  catching check-then-act claim races and TOCTOU read-then-write bugs
  deterministically without deadlocking correct row-locking code.
"""

import re
import threading
import time
from collections.abc import Callable
from typing import Any, Generic, Literal, TypeAlias, TypeVar

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.backends.postgresql.psycopg_any import sql as pg_sql

from pytest_obligation._interleave import Interleaver
from pytest_obligation.crash_histories import ExternalCall, _seam_hook
from pytest_obligation.integrations.django.worker_connections import (
    backend_pid,
    database_worker_connection,
    end_stalled_worker_sessions,
    worker_connection_wrapper,
)
from pytest_obligation.integrations.django.writes import require_postgresql
from pytest_obligation.models import HarnessModel

ResultT = TypeVar("ResultT")
FirstT = TypeVar("FirstT")
SecondT = TypeVar("SecondT")
SqlMatcher: TypeAlias = str | re.Pattern[str] | Callable[[str], bool]


class LockWaitResult(HarnessModel, Generic[ResultT]):
    """Outcome of :func:`probe_lock_wait_freshness`."""

    #: Whether PostgreSQL confirmed the waiter session blocked on the holder's row lock.
    blocked: bool
    #: The value returned by ``waiter()``.
    value: ResultT


class InterleaveResult(HarnessModel, Generic[FirstT, SecondT]):
    """Outcome of :func:`interleave_at_sql_boundary`."""

    first: FirstT
    second: SecondT
    #: Whether PostgreSQL reported the second connection blocked on the first's lock while paused.
    second_blocked: bool = False


def _join_worker(thread: threading.Thread, wrappers: list[BaseDatabaseWrapper], timeout: float) -> None:
    thread.join(timeout=timeout)
    if thread.is_alive():
        end_stalled_worker_sessions(wrappers)
        thread.join(timeout=2.0)
        raise TimeoutError(f"database worker did not finish within {timeout}s")


def _wait_until_blocked_or_done(
    holder_pid: int,
    target_pid: int,
    done: threading.Event,
    *,
    probe_cursor: Any,
    deadline: float,
) -> bool:
    """Poll ``pg_blocking_pids()`` until ``holder_pid`` blocks ``target_pid`` or ``done`` fires."""
    while time.monotonic() < deadline and not done.is_set():
        probe_cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder_pid, target_pid])
        row = probe_cursor.fetchone()
        if row is not None and row[0]:
            return True
        done.wait(timeout=0.005)
    return False


class _BoundedWorker(Generic[ResultT]):
    """A worker thread owning a bounded PostgreSQL connection and reporting its backend PID."""

    def __init__(self, operation: Callable[[], ResultT], *, using: str, timeout: float, name: str) -> None:
        self.pid_ready = threading.Event()
        self.done = threading.Event()
        self.pids: list[int] = []
        self.wrappers: list[BaseDatabaseWrapper] = []
        self.results: list[ResultT] = []
        self.errors: list[BaseException] = []
        self.thread = threading.Thread(
            target=self._run,
            args=(operation, using, timeout),
            name=name,
            daemon=True,
        )

    def _run(self, operation: Callable[[], ResultT], using: str, timeout: float) -> None:
        timeout_ms = max(int(timeout * 1000), 1000)
        try:
            with database_worker_connection(
                using=using,
                statement_timeout_ms=timeout_ms,
                lock_timeout_ms=timeout_ms,
                idle_in_transaction_timeout_ms=timeout_ms,
            ):
                wrapper = worker_connection_wrapper(using)
                self.wrappers.append(wrapper)
                self.pids.append(backend_pid(wrapper))
                self.pid_ready.set()
                self.results.append(operation())
        except BaseException as exc:  # noqa: BLE001
            self.errors.append(exc)
            self.pid_ready.set()
        finally:
            self.done.set()

    def start_and_wait_pid(self, timeout: float) -> int | None:
        self.thread.start()
        assert self.pid_ready.wait(timeout=max(0.0, timeout)), "worker thread never acquired a database connection"
        return self.pids[0] if self.pids else None

    def join(self, timeout: float) -> None:
        if self.thread.ident is not None:
            _join_worker(self.thread, self.wrappers, timeout)


def probe_lock_wait_freshness(
    lock_and_mutate: Callable[[], object],
    waiter: Callable[[], ResultT],
    *,
    using: str = DEFAULT_DB_ALIAS,
    timeout: float = 5.0,
    require_block: bool = True,
) -> LockWaitResult[ResultT]:
    """
    Hold a row lock while mutating related state, wait until ``waiter`` blocks on it, then commit.

    Runs ``lock_and_mutate`` inside a real PostgreSQL transaction on the calling
    thread, starts ``waiter`` on a worker thread with its own bounded database
    connection, polls ``pg_blocking_pids()`` until PostgreSQL confirms the
    waiter is blocked on the holder (or the waiter finishes early), and only
    then commits the holder transaction.

    When ``require_block=True`` (the default), finishing without ever blocking
    on the holder fails the positive control: the probe did not exercise a
    lock-wait snapshot race.
    """
    require_postgresql(using, "the lock-wait freshness probe", "it inspects pg_blocking_pids()")
    database = connections[using]
    assert database.get_autocommit() and not database.in_atomic_block, (
        "probe_lock_wait_freshness must run outside an enclosing transaction.atomic() block "
        "(use @pytest.mark.django_db(transaction=True)) so the holder transaction can really commit"
    )
    assert timeout > 0, "timeout must be positive"

    worker = _BoundedWorker(waiter, using=using, timeout=timeout, name="lock-wait-worker")
    blocked = False
    try:
        with transaction.atomic(using=using):
            holder_pid = backend_pid(database)
            lock_and_mutate()
            waiter_pid = worker.start_and_wait_pid(timeout)
            if waiter_pid is not None:
                with database.cursor() as cursor:
                    blocked = _wait_until_blocked_or_done(
                        holder_pid,
                        waiter_pid,
                        worker.done,
                        probe_cursor=cursor,
                        deadline=time.monotonic() + timeout,
                    )
    finally:
        worker.join(timeout)
    if worker.errors:
        raise worker.errors[0]
    if require_block:
        assert blocked, (
            "waiter finished without blocking on the holder's row lock in pg_blocking_pids(); "
            "the probe did not exercise a PostgreSQL READ COMMITTED lock-wait snapshot race"
        )
    assert worker.results, "waiter returned no result"
    return LockWaitResult(blocked=blocked, value=worker.results[0])


def probe_concurrent_column_edit(
    seam: ExternalCall,
    transition: Callable[[], ResultT],
    concurrent_edit: Callable[[], object],
    *,
    using: str = DEFAULT_DB_ALIAS,
    on_call: int = 1,
    timeout: float = 5.0,
) -> ResultT:
    """
    Commit ``concurrent_edit`` on a second database connection when ``transition`` crosses ``seam``.

    Reproduces a concurrent update to an unrelated column while a worker holds
    a stale in-memory ORM object across external I/O. Fails its positive
    control if ``transition`` never reaches ``seam`` ``on_call`` times.
    """
    require_postgresql(using, "the concurrent column-edit probe", "it commits on a concurrent worker connection")
    assert connections[using].get_autocommit() and not connections[using].in_atomic_block, (
        "probe_concurrent_column_edit must run outside an enclosing transaction.atomic() block "
        "(use @pytest.mark.django_db(transaction=True)) so the second connection can see and commit rows"
    )
    assert on_call >= 1, "on_call must be at least 1"
    assert timeout > 0, "timeout must be positive"

    calls = 0
    fired = 0
    edit_error: list[BaseException] = []

    def run_edit_on_second_connection() -> None:
        worker_wrappers: list[BaseDatabaseWrapper] = []
        error: list[BaseException] = []

        def worker() -> None:
            timeout_ms = max(int(timeout * 1000), 1000)
            try:
                with database_worker_connection(
                    using=using,
                    statement_timeout_ms=timeout_ms,
                    lock_timeout_ms=timeout_ms,
                    idle_in_transaction_timeout_ms=timeout_ms,
                ):
                    worker_wrappers.append(worker_connection_wrapper(using))
                    concurrent_edit()
            except BaseException as exc:  # noqa: BLE001
                error.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        _join_worker(thread, worker_wrappers, timeout)
        if error:
            raise error[0]

    def on_after_call() -> None:
        nonlocal calls, fired
        calls += 1
        if calls == on_call:
            try:
                run_edit_on_second_connection()
            except BaseException as exc:
                edit_error.append(exc)
                raise
            fired += 1

    with _seam_hook(seam, after=on_after_call):
        outcome = transition()
    if edit_error:
        raise edit_error[0]
    assert fired == 1, (
        f"concurrent column-edit probe positive control failed: transition called {seam} {calls} time(s), "
        f"never reaching call {on_call}, so concurrent_edit never ran"
    )
    return outcome


def _sql_text(sql: Any, raw_connection: Any) -> str:
    if isinstance(sql, pg_sql.Composable) and raw_connection is not None:
        return str(sql.as_string(raw_connection))
    if isinstance(sql, (bytes, bytearray)):
        return sql.decode("utf-8", errors="replace")
    return str(sql)


def _sql_predicate(match: SqlMatcher) -> Callable[[str], bool]:
    if callable(match):
        return match
    if isinstance(match, re.Pattern):
        return lambda text: match.search(text) is not None
    assert match, "match string must be non-empty"
    needle = match.casefold()
    return lambda text: needle in text.casefold()


def _wait_for_second_or_block(
    database: BaseDatabaseWrapper,
    first_pid: int,
    second_pid: int,
    second_done: threading.Event,
    *,
    deadline: float,
) -> bool:
    """
    Wait until ``second`` either finishes or blocks on ``first_pid`` in PostgreSQL.

    Polls ``pg_blocking_pids()`` on an isolated raw probe connection (only opened
    if ``second`` does not complete within a short fast path) so ``first``'s
    active cursor, transaction, and ``execute_wrapper`` are never disturbed.
    """
    fast_wait = min(0.01, max(0.0, deadline - time.monotonic()))
    if second_done.wait(timeout=fast_wait):
        return False
    # Own a driver connection. Django's get_new_connection() can check one out
    # of a pool, where closing the raw connection would leak the pool slot.
    probe_conn: Any = DatabaseWrapper.Database.connect(**database.get_connection_params())
    try:
        probe_conn.autocommit = True
        with probe_conn.cursor() as probe_cursor:
            return _wait_until_blocked_or_done(
                first_pid,
                second_pid,
                second_done,
                probe_cursor=probe_cursor,
                deadline=deadline,
            )
    finally:
        probe_conn.close()


class _SqlBoundaryInterleaver(Generic[SecondT]):
    """Stateful ``execute_wrapper`` pausing ``first`` once at a matching SQL boundary."""

    def __init__(
        self,
        database: BaseDatabaseWrapper,
        second: Callable[[], SecondT],
        *,
        predicate: Callable[[str], bool],
        when: Literal["before", "after"],
        on_match: int,
        using: str,
        timeout: float,
    ) -> None:
        self._database = database
        self._second = second
        self._predicate = predicate
        self._when = when
        self._on_match = on_match
        self._using = using
        self._timeout = timeout
        self.matches = 0
        self.second_blocked = False
        self.worker: _BoundedWorker[SecondT] | None = None
        self.boundary_error: Exception | None = None

    def _run_second(self) -> None:
        deadline = time.monotonic() + self._timeout
        self.worker = _BoundedWorker(
            self._second, using=self._using, timeout=self._timeout, name="sql-interleave-second"
        )
        second_pid = self.worker.start_and_wait_pid(deadline - time.monotonic())
        if second_pid is not None:
            self.second_blocked = _wait_for_second_or_block(
                self._database,
                backend_pid(self._database),
                second_pid,
                self.worker.done,
                deadline=deadline,
            )
            if not self.second_blocked and not self.worker.done.is_set():
                raise TimeoutError(
                    f"second() neither finished nor blocked on first() at the SQL boundary within {self._timeout:g}s"
                )
        if self.worker.errors:
            raise self.worker.errors[0]

    def _trigger_second(self) -> None:
        try:
            self._run_second()
        except Exception as error:
            # Application SQL retries may catch this; keep it so the caller still reports schedule failure.
            self.boundary_error = error
            raise

    def __call__(
        self,
        execute: Callable[..., Any],
        sql: Any,
        params: Any,
        many: bool,
        context: dict[str, Any],
    ) -> Any:
        is_target = False
        if self.worker is None and self._predicate(_sql_text(sql, self._database.connection)):
            self.matches += 1
            is_target = self.matches == self._on_match
        if is_target and self._when == "before":
            self._trigger_second()
        result = execute(sql, params, many, context)
        if is_target and self._when == "after":
            self._trigger_second()
        return result

    def finish_worker(self) -> None:
        if self.worker is None:
            return
        if self.boundary_error is not None:
            # Primary boundary error is already captured; end any stalled session immediately
            # rather than waiting a second full timeout or shadowing boundary_error.
            if self.worker.thread.is_alive():
                end_stalled_worker_sessions(self.worker.wrappers)
                self.worker.thread.join(timeout=min(self._timeout, 2.0))
            return
        self.worker.join(self._timeout)


def interleave_at_sql_boundary(
    first: Callable[[], FirstT],
    second: Callable[[], SecondT],
    *,
    match: SqlMatcher,
    when: Literal["before", "after"] = "after",
    on_match: int = 1,
    using: str = DEFAULT_DB_ALIAS,
    timeout: float = 5.0,
) -> InterleaveResult[FirstT, SecondT]:
    """
    Pause ``first`` at a matching SQL statement while ``second`` runs on a second PostgreSQL connection.

    Deterministically reproduces check-then-act races (such as reading a ready row
    without ``FOR UPDATE``, or checking a snapshot version in Python before issuing
    an unguarded ``UPDATE``) without relying on thread timing.

    When ``first`` holds a PostgreSQL row lock that blocks ``second``,
    ``pg_blocking_pids()`` confirms the wait and ``first`` resumes immediately to
    finish and commit so ``second`` unblocks cleanly instead of deadlocking.
    Fails its positive control if ``first`` never executes ``on_match`` statements
    matching ``match``.
    """
    require_postgresql(using, "the SQL boundary interleaver", "it inspects pg_blocking_pids() across two connections")
    database = connections[using]
    assert database.get_autocommit() and not database.in_atomic_block, (
        "interleave_at_sql_boundary must run outside an enclosing transaction.atomic() block "
        "(use @pytest.mark.django_db(transaction=True)) so both connections can see and commit rows"
    )
    assert when in ("before", "after"), f"when must be 'before' or 'after' (got {when!r})"
    assert on_match >= 1, "on_match must be at least 1"
    assert timeout > 0, "timeout must be positive"

    interleaver = _SqlBoundaryInterleaver(
        database,
        second,
        predicate=_sql_predicate(match),
        when=when,
        on_match=on_match,
        using=using,
        timeout=timeout,
    )
    try:
        with database.execute_wrapper(interleaver):
            first_outcome = first()
    finally:
        interleaver.finish_worker()
    if interleaver.boundary_error is not None:
        raise interleaver.boundary_error
    if interleaver.worker is not None and interleaver.worker.errors:
        raise interleaver.worker.errors[0]
    assert interleaver.worker is not None, (
        f"SQL boundary interleaver positive control failed: first() executed {interleaver.matches} SQL statement(s) "
        f"matching {match!r}, never reaching match {on_match}, so second() never ran"
    )
    assert interleaver.worker.results, "second() returned no result"
    return InterleaveResult(
        first=first_outcome,
        second=interleaver.worker.results[0],
        second_blocked=interleaver.second_blocked,
    )


def django_sql_interleaver(
    *,
    match: SqlMatcher,
    when: Literal["before", "after"] = "after",
    on_match: int = 1,
    using: str = DEFAULT_DB_ALIAS,
    timeout: float = 5.0,
) -> Interleaver:
    """
    Build a deterministic SQL-boundary interleaver for Profile B and Profile E bindings.

    Pass the returned callable as :attr:`~pytest_obligation.FencedOwnership.claim_interleaver`
    or :attr:`~pytest_obligation.SupersededSnapshot.interleave_supersede`.
    """

    def interleave(first: Callable[[], Any], second: Callable[[], Any]) -> tuple[Any, Any]:
        outcome = interleave_at_sql_boundary(
            first,
            second,
            match=match,
            when=when,
            on_match=on_match,
            using=using,
            timeout=timeout,
        )
        return (outcome.first, outcome.second)

    return interleave
