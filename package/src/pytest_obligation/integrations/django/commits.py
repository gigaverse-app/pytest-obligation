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

import re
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
    statement_text,
)
from pytest_obligation.worker_death import CommitWorker, capture_call_site

_MAX_PROVENANCE_WRITES = 3
_SAVEPOINT_RE = re.compile(r"^SAVEPOINT\s+(?P<name>\S+)", re.IGNORECASE)
_RELEASE_SAVEPOINT_RE = re.compile(r"^RELEASE\s+(?:SAVEPOINT\s+)?(?P<name>\S+)", re.IGNORECASE)
_ROLLBACK_TO_SAVEPOINT_RE = re.compile(
    r"^ROLLBACK\s+(?:(?:WORK|TRANSACTION)\s+)?TO\s+(?:SAVEPOINT\s+)?(?P<name>\S+)",
    re.IGNORECASE,
)


def _normalize_savepoint(token: str) -> str:
    return token.rstrip(";").strip('"').casefold()


class _PendingWrites:
    """Track uncommitted writes and their earliest call site across savepoints."""

    def __init__(self) -> None:
        # Stack of (savepoint_name | None, writes, first_call_site). Frame 0 is the outer transaction.
        self._frames: list[tuple[str | None, list[str], str | None]] = [(None, [], None)]

    def clear(self) -> None:
        self._frames = [(None, [], None)]

    def record(self, summary: str, capture_site: Callable[[], str | None]) -> None:
        name, writes, site = self._frames[-1]
        if site is None:
            site = capture_site()
        if summary not in writes:
            writes.append(summary)
        self._frames[-1] = (name, writes, site)

    def _find_savepoint(self, name: str) -> int | None:
        for index in range(len(self._frames) - 1, 0, -1):
            if self._frames[index][0] == name:
                return index
        return None

    def savepoint(self, name: str) -> None:
        self._frames.append((name, [], None))

    def release_savepoint(self, name: str) -> None:
        index = self._find_savepoint(name)
        if index is None:
            return
        released = self._frames[index:]
        del self._frames[index:]
        parent_name, parent_writes, parent_site = self._frames[-1]
        for _, writes, site in released:
            if parent_site is None and site is not None:
                parent_site = site
            for summary in writes:
                if summary not in parent_writes:
                    parent_writes.append(summary)
        self._frames[-1] = (parent_name, parent_writes, parent_site)

    def rollback_to_savepoint(self, name: str) -> None:
        index = self._find_savepoint(name)
        if index is None:
            return
        # PostgreSQL keeps the target savepoint alive while discarding its writes and any nested savepoints.
        del self._frames[index + 1 :]
        self._frames[index] = (name, [], None)

    def apply_control(self, sql: str, keyword: str) -> bool:
        """Apply savepoint or full-rollback control statements; return True when handled."""
        if keyword == "SAVEPOINT":
            match = _SAVEPOINT_RE.match(statement_text(sql))
            if match is not None:
                self.savepoint(_normalize_savepoint(match.group("name")))
            return True
        if keyword == "RELEASE":
            match = _RELEASE_SAVEPOINT_RE.match(statement_text(sql))
            if match is not None:
                self.release_savepoint(_normalize_savepoint(match.group("name")))
            return True
        if keyword == "ROLLBACK":
            match = _ROLLBACK_TO_SAVEPOINT_RE.match(statement_text(sql))
            if match is not None:
                self.rollback_to_savepoint(_normalize_savepoint(match.group("name")))
            else:
                self.clear()
            return True
        return False

    def flush(self) -> tuple[str, str | None]:
        collected: list[str] = []
        first_site: str | None = None
        for _, writes, site in self._frames:
            if first_site is None and site is not None:
                first_site = site
            for summary in writes:
                if summary in collected:
                    continue
                if len(collected) < _MAX_PROVENANCE_WRITES:
                    collected.append(summary)
                elif collected[-1] != "...":
                    collected.append("...")
        self.clear()
        return (", ".join(collected) if collected else "COMMIT"), first_site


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
    pending = _PendingWrites()

    def commit() -> Any:
        worker.refuse_if_dead()
        summary, site = pending.flush()
        result = original_commit()
        worker.committed(provenance=_commit_provenance(summary, site))
        return result

    def rollback() -> Any:
        pending.clear()
        return original_rollback()

    def statement(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]) -> Any:
        if worker.dead and leading_keyword(sql) == "ROLLBACK":
            # Unwinding savepoints after a death mid-transaction: the server would roll back anyway.
            return execute(sql, params, many, context)
        worker.refuse_if_dead()
        # Outside a transaction a write commits by itself; inside one, only a SQL COMMIT is a boundary,
        # and the transaction stays its owner's (a rollback must still roll back).
        result, committed = execute_reporting_autocommit_write(execute, sql, params, many, context)
        keyword = leading_keyword(sql)
        if committed:
            if keyword in {"COMMIT", "END"}:
                summary, site = pending.flush()
                worker.committed(provenance=_commit_provenance(summary, site))
            else:
                summary = statement_summary(sql, context["cursor"])
                worker.committed(provenance=_commit_provenance(summary))
        elif not pending.apply_control(sql, keyword):
            write = row_write(sql, context["cursor"])
            if write is not None:
                pending.record(str(write), lambda: capture_call_site(production_packages()))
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
