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
"""

import functools
import inspect
import threading
import time
from collections.abc import Callable
from typing import Any, Generic, TypeVar

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper

from pytest_obligation.crash_histories import ExternalCall, _install
from pytest_obligation.integrations.django.worker_connections import (
    database_worker_connection,
    end_stalled_worker_sessions,
    worker_connection_wrapper,
)
from pytest_obligation.integrations.django.writes import require_postgresql
from pytest_obligation.models import HarnessModel

ResultT = TypeVar("ResultT")


class LockWaitResult(HarnessModel, Generic[ResultT]):
    """Outcome of :func:`probe_lock_wait_freshness`."""

    #: Whether PostgreSQL confirmed the waiter session blocked on the holder's row lock.
    blocked: bool
    #: The value returned by ``waiter()``.
    value: ResultT


def _backend_pid(using: str) -> int:
    with connections[using].cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        row = cursor.fetchone()
        assert row is not None
        return int(row[0])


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
    assert not database.in_atomic_block, (
        "probe_lock_wait_freshness must run outside an enclosing transaction.atomic() block "
        "(use @pytest.mark.django_db(transaction=True)) so the holder transaction can really commit"
    )
    assert timeout > 0, "timeout must be positive"

    pid_ready = threading.Event()
    waiter_done = threading.Event()
    waiter_pid: list[int] = []
    waiter_wrapper: list[BaseDatabaseWrapper] = []
    waiter_result: list[ResultT] = []
    waiter_error: list[BaseException] = []

    def run_waiter() -> None:
        timeout_ms = max(int(timeout * 1000), 1000)
        try:
            with database_worker_connection(
                statement_timeout_ms=timeout_ms,
                lock_timeout_ms=timeout_ms,
                idle_in_transaction_timeout_ms=timeout_ms,
            ):
                waiter_wrapper.append(worker_connection_wrapper())
                waiter_pid.append(_backend_pid(using))
                pid_ready.set()
                waiter_result.append(waiter())
        except BaseException as exc:  # noqa: BLE001
            waiter_error.append(exc)
            pid_ready.set()
        finally:
            waiter_done.set()

    blocked = False
    thread = threading.Thread(target=run_waiter, daemon=True)
    with transaction.atomic(using=using):
        holder_pid = _backend_pid(using)
        lock_and_mutate()
        thread.start()
        assert pid_ready.wait(timeout=timeout), "waiter thread never acquired a database connection"
        if waiter_pid:
            target_pid = waiter_pid[0]
            deadline = time.monotonic() + timeout
            with database.cursor() as cursor:
                while time.monotonic() < deadline and not waiter_done.is_set():
                    cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder_pid, target_pid])
                    row = cursor.fetchone()
                    if row is not None and row[0]:
                        blocked = True
                        break
                    time.sleep(0.005)
    # Holder transaction just committed here; waiter wakes up with its statement snapshot.
    thread.join(timeout=timeout)
    if thread.is_alive():
        end_stalled_worker_sessions(waiter_wrapper)
        thread.join(timeout=2.0)
        raise TimeoutError(f"waiter thread did not finish within {timeout}s after holder committed")
    if waiter_error:
        raise waiter_error[0]
    if require_block:
        assert blocked, (
            "waiter finished without blocking on the holder's row lock in pg_blocking_pids(); "
            "the probe did not exercise a PostgreSQL READ COMMITTED lock-wait snapshot race"
        )
    assert waiter_result, "waiter returned no result"
    return LockWaitResult(blocked=blocked, value=waiter_result[0])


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
    assert not connections[using].in_atomic_block, (
        "probe_concurrent_column_edit must run outside an enclosing transaction.atomic() block "
        "(use @pytest.mark.django_db(transaction=True)) so the second connection can see and commit rows"
    )
    assert on_call >= 1, "on_call must be at least 1"
    assert timeout > 0, "timeout must be positive"

    original = getattr(seam.owner, seam.attribute)
    descriptor = inspect.getattr_static(seam.owner, seam.attribute)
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
                    statement_timeout_ms=timeout_ms,
                    lock_timeout_ms=timeout_ms,
                    idle_in_transaction_timeout_ms=timeout_ms,
                ):
                    worker_wrappers.append(worker_connection_wrapper())
                    concurrent_edit()
            except BaseException as exc:  # noqa: BLE001
                error.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(timeout=timeout)
        if thread.is_alive():
            end_stalled_worker_sessions(worker_wrappers)
            thread.join(timeout=2.0)
            raise TimeoutError(f"concurrent_edit did not finish within {timeout}s (likely blocked on a lock)")
        if error:
            edit_error.append(error[0])
            raise error[0]

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                nonlocal calls, fired
                result = await fn(*args, **kwargs)
                calls += 1
                if calls == on_call:
                    fired += 1
                    run_edit_on_second_connection()
                return result

            return async_wrapper

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls, fired
            result = fn(*args, **kwargs)
            calls += 1
            if calls == on_call:
                fired += 1
                run_edit_on_second_connection()
            return result

        return sync_wrapper

    replacement: object
    if isinstance(seam.owner, type) and isinstance(descriptor, staticmethod):
        replacement = staticmethod(wrap(original))
    elif isinstance(seam.owner, type) and isinstance(descriptor, classmethod):
        replacement = classmethod(wrap(descriptor.__func__))
    else:
        replacement = wrap(original)

    restore = _install(seam.owner, seam.attribute, replacement)
    try:
        outcome = transition()
    finally:
        restore()
    if edit_error:
        raise edit_error[0]
    assert fired == 1, (
        f"concurrent column-edit probe positive control failed: transition called {seam} {calls} time(s), "
        f"never reaching call {on_call}, so concurrent_edit never ran"
    )
    return outcome
