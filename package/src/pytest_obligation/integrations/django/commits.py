"""
Count a worker's commits on Django's default connection, and kill it inside one.

This is the Django host's :class:`~pytest_obligation.host.WorkerKiller`. Inside
the context every commit on the calling thread's default connection is
counted: an outermost ``COMMIT``, a ``COMMIT`` a statement issues itself, and
every autocommit statement that wrote — including a ``SELECT`` that writes
through a function or a zero-row ``UPDATE`` whose predicate does, which
:func:`~pytest_obligation.integrations.django.writes.execute_reporting_autocommit_write`
detects from PostgreSQL's transaction-id assignment rather than the statement's
text. An anonymous ``DO`` block, which may commit itself, runs unwrapped and
always counts. Observing never takes over a
transaction someone else owns. A known gap: a write made by ``CALL`` is not
counted, since a procedure may commit itself and so is never wrapped. Right after
the chosen commit the worker dies: callbacks registered with
``transaction.on_commit`` are dropped (Django would run them only later), and
every further statement raises :class:`~pytest_obligation.worker_death.WorkerDied`,
so ``finally`` blocks cannot write what a dead process never would. Rollbacks
still run, as the server would roll back a disconnected session anyway. On exit
a dead worker's connection is closed, releasing its advisory locks and session
state.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.base.base import BaseDatabaseWrapper

from pytest_obligation.host import production_packages
from pytest_obligation.integrations.django.writes import (
    execute_reporting_autocommit_write,
    leading_keyword,
    require_postgresql,
    row_write,
    statement_summary,
)
from pytest_obligation.worker_death import CommitWorker, capture_call_site

_MAX_PROVENANCE_WRITES = 3


def _record_pending_write(pending: list[str], summary: str) -> None:
    if summary in pending:
        return
    if len(pending) < _MAX_PROVENANCE_WRITES:
        pending.append(summary)
    elif pending[-1] != "...":
        pending.append("...")


def _commit_provenance(summary: str, site: str | None = None) -> str:
    resolved_site = site or capture_call_site(production_packages())
    return f"{summary} at {resolved_site}" if resolved_site else summary


class DjangoWorker(CommitWorker):
    """The worker a crash history interrupts: its commit count and whether it died."""

    def __init__(self, connection: BaseDatabaseWrapper, kill_after: int | None) -> None:
        # Drop callbacks before the death escapes the commit boundary.
        super().__init__(kill_after, on_death=lambda: connection.run_on_commit.clear())


@contextmanager
def django_worker_killer(kill_after: int | None) -> Iterator[DjangoWorker]:
    """Count commits on this thread's default connection; die right after commit ``kill_after``."""
    require_postgresql(DEFAULT_DB_ALIAS, "the commit counter", "it reads transaction-id assignment")
    target = connections[DEFAULT_DB_ALIAS]
    worker = DjangoWorker(target, kill_after)
    original_commit = target.commit
    original_rollback = target.rollback
    pending_writes: list[str] = []
    pending_site: str | None = None

    def flush_pending() -> tuple[str, str | None]:
        nonlocal pending_site
        summary = ", ".join(pending_writes) if pending_writes else "COMMIT"
        site = pending_site
        pending_writes.clear()
        pending_site = None
        return summary, site

    def commit() -> Any:
        worker.refuse_if_dead()
        summary, site = flush_pending()
        result = original_commit()
        worker.committed(provenance=_commit_provenance(summary, site))
        return result

    def rollback() -> Any:
        nonlocal pending_site
        pending_writes.clear()
        pending_site = None
        return original_rollback()

    def statement(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]) -> Any:
        nonlocal pending_site
        if worker.dead and leading_keyword(sql) == "ROLLBACK":
            # Unwinding savepoints after a death mid-transaction: the server would roll back anyway.
            return execute(sql, params, many, context)
        worker.refuse_if_dead()
        # Outside a transaction a write commits by itself; inside one, only a SQL COMMIT is a boundary,
        # and the transaction stays its owner's (a rollback must still roll back).
        result, committed = execute_reporting_autocommit_write(execute, sql, params, many, context)
        if committed:
            if leading_keyword(sql) in {"COMMIT", "END"}:
                summary, site = flush_pending()
                worker.committed(provenance=_commit_provenance(summary, site))
            else:
                summary = statement_summary(sql, context["cursor"])
                worker.committed(provenance=_commit_provenance(summary))
        else:
            keyword = leading_keyword(sql)
            if keyword == "ROLLBACK" and "SAVEPOINT" not in sql.upper():
                pending_writes.clear()
                pending_site = None
            else:
                write = row_write(sql, context["cursor"])
                if write is not None:
                    if pending_site is None:
                        pending_site = capture_call_site(production_packages())
                    _record_pending_write(pending_writes, str(write))
        return result

    try:
        with pytest.MonkeyPatch.context() as patch, target.execute_wrapper(statement):
            # Observe the effective method, including an adopter's instance
            # override. Restoring the dictionary key preserves its exact binding
            # or absence; setattr would leave a bound method shadowing the class.
            patch.setitem(vars(target), "commit", commit)
            patch.setitem(vars(target), "rollback", rollback)
            yield worker
    finally:
        if worker.dead:
            # A dead process's session ends with it: advisory locks, session
            # settings and temporary tables must not survive into recovery, nor
            # into the next test when a history is rejected while its worker is dead.
            target.close()
