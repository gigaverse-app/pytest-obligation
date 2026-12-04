"""
Count a worker's commits across Django PostgreSQL connections, and kill it inside one.

This is the Django host's :class:`~pytest_obligation.host.WorkerKiller`. Inside
the context every commit on the watched PostgreSQL connections of the calling
thread is counted: an outermost ``COMMIT``, a ``COMMIT`` a statement issues
itself, and every autocommit statement that wrote — including a ``SELECT`` that
writes through a function or a zero-row ``UPDATE`` whose predicate does, which
:func:`~pytest_obligation.integrations.django.writes.execute_reporting_autocommit_write`
detects from PostgreSQL's transaction-id assignment rather than the statement's
text. An anonymous ``DO`` block, which may commit itself, runs unwrapped and
always counts. Observing never takes over a transaction someone else owns.

By default, all configured non-mirrored PostgreSQL aliases are watched (always
including ``default``). Pass ``aliases=(...)`` to watch a specific set of
aliases (for example, to include a replica alias or restrict to one database).
Any commit or autocommit row-write that escapes to an unwatched alias or another
thread while the killer is active is recorded in ``worker.unobserved_commits``;
pass ``fail_on_unobserved=True`` (or ``strict_commit_visibility=True`` on
:func:`~pytest_obligation.integrations.django.django_host`) to fail loudly when
commits escape the observed boundary.

Right after the chosen commit the worker dies: callbacks registered with
``transaction.on_commit`` on every watched connection are dropped (Django would
run them only later), and every further statement on those connections raises
:class:`~pytest_obligation.worker_death.WorkerDied`, so ``finally`` blocks
cannot write what a dead process never would. Rollbacks still run, as the server
would roll back a disconnected session anyway. On exit a dead worker's watched
connections are closed, releasing their advisory locks and session state.
"""

import re
import threading
from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import CursorWrapper

from pytest_obligation.host import production_packages
from pytest_obligation.integrations.django.selection import _mirrored_aliases
from pytest_obligation.integrations.django.writes import (
    execute_reporting_autocommit_write,
    leading_keyword,
    require_postgresql,
    row_write,
    statement_summary,
    statement_text,
    validate_database_aliases,
)
from pytest_obligation.models import HarnessModel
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


class UnobservedCommit(HarnessModel):
    """A commit or autocommit write that occurred on an unwatched alias or another thread."""

    alias: str
    thread_id: int
    thread_name: str
    detail: str

    def __str__(self) -> str:
        return f"{self.detail} on alias {self.alias!r} (thread {self.thread_name!r})"


class DjangoWorker(CommitWorker):
    """The worker a crash history interrupts: its commit count, watched aliases, and unobserved escapes."""

    def __init__(self, watched_connections: tuple[BaseDatabaseWrapper, ...], kill_after: int | None) -> None:
        def clear_callbacks() -> None:
            for conn in watched_connections:
                conn.run_on_commit.clear()

        # Drop callbacks across every watched connection before the death escapes the commit boundary.
        super().__init__(kill_after, on_death=clear_callbacks)
        self.aliases: tuple[str, ...] = tuple(conn.alias for conn in watched_connections)
        self.unobserved_commits: list[UnobservedCommit] = []


# Process-wide hook for detecting commits on unwatched aliases or background threads while a killer is active.
# _active_entries is an immutable copy-on-write snapshot so the hot SQL path never acquires _observer_lock.
_observer_lock = threading.RLock()
_active_observers: dict[object, tuple[frozenset[tuple[int, str]], DjangoWorker]] = {}
_active_entries: tuple[tuple[frozenset[tuple[int, str]], DjangoWorker], ...] = ()
_observer_hooks = ExitStack()
_NON_PG_WRITE_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE"})


def _record_unobserved(alias: str, detail: str) -> None:
    tid = threading.get_ident()
    tname = threading.current_thread().name
    key = (tid, alias)
    with _observer_lock:
        for watched, worker in _active_entries:
            if key not in watched:
                worker.unobserved_commits.append(
                    UnobservedCommit(alias=alias, thread_id=tid, thread_name=tname, detail=detail)
                )


def _is_unwatched(alias: str) -> bool:
    key = (threading.get_ident(), alias)
    return any(key not in watched for watched, _ in _active_entries)


def _unobserved_statement_detail(cursor: CursorWrapper, sql: str) -> str | None:
    """Return a commit description when an unwatched statement just committed, or None."""
    if cursor.db.vendor == "postgresql":
        raw = cursor.db.connection
        if raw is not None and int(raw.info.transaction_status) != 0:
            return None
        if (cursor.cursor.statusmessage or "") == "COMMIT":
            return "COMMIT"
        write = row_write(sql, cursor)
        return str(write) if write is not None else None
    if not cursor.db.get_autocommit():
        return None
    keyword = leading_keyword(sql)
    if keyword == "COMMIT":
        return "COMMIT"
    if keyword in _NON_PG_WRITE_KEYWORDS and (cursor.rowcount or 0) > 0:
        return f"{keyword} ?"
    return None


def _install_unobserved_hooks(stack: ExitStack) -> None:
    original_commit = BaseDatabaseWrapper.commit
    original_execute = CursorWrapper.execute
    original_executemany = CursorWrapper.executemany

    def guarded_commit(db: BaseDatabaseWrapper) -> Any:
        result = original_commit(db)
        if _is_unwatched(db.alias):
            _record_unobserved(db.alias, "COMMIT")
        return result

    def guarded_exec(original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(cursor: CursorWrapper, sql: str, params: Any = None) -> Any:
            alias = cursor.db.alias
            if not _is_unwatched(alias):
                return original(cursor, sql, params)
            result = original(cursor, sql, params)
            # Only report commits that already landed (autocommit or raw SQL COMMIT); uncommitted writes
            # inside an explicit transaction will be reported by guarded_commit if and when they commit.
            detail = _unobserved_statement_detail(cursor, sql)
            if detail is not None:
                _record_unobserved(alias, detail)
            return result

        return wrapped

    stack.enter_context(patch.object(BaseDatabaseWrapper, "commit", guarded_commit))
    stack.enter_context(patch.object(CursorWrapper, "execute", guarded_exec(original_execute)))
    stack.enter_context(patch.object(CursorWrapper, "executemany", guarded_exec(original_executemany)))


@contextmanager
def _watching_unobserved(worker: DjangoWorker, aliases: tuple[str, ...]) -> Iterator[None]:
    global _active_entries
    tid = threading.get_ident()
    watched = frozenset((tid, alias) for alias in aliases)
    token = object()
    with _observer_lock:
        if not _active_observers:
            with ExitStack() as installing:
                _install_unobserved_hooks(installing)
                _observer_hooks.enter_context(installing.pop_all())
        _active_observers[token] = (watched, worker)
        _active_entries = tuple(_active_observers.values())
    try:
        yield
    finally:
        with _observer_lock:
            del _active_observers[token]
            _active_entries = tuple(_active_observers.values())
            if not _active_observers:
                _observer_hooks.close()


def _resolve_aliases(aliases: Collection[str] | None) -> tuple[str, ...]:
    if aliases is not None:
        resolved = validate_database_aliases(aliases, context="django_worker_killer")
        for alias in resolved:
            require_postgresql(alias, "the commit counter", "it reads transaction-id assignment")
        return resolved
    require_postgresql(DEFAULT_DB_ALIAS, "the commit counter", "it reads transaction-id assignment")
    mirrored = _mirrored_aliases()
    writable = [DEFAULT_DB_ALIAS]
    for alias in connections:
        if alias != DEFAULT_DB_ALIAS and alias not in mirrored and connections[alias].vendor == "postgresql":
            writable.append(alias)
    return tuple(writable)


@contextmanager
def django_worker_killer(
    kill_after: int | None,
    *,
    aliases: Collection[str] | None = None,
    fail_on_unobserved: bool = False,
) -> Iterator[DjangoWorker]:
    """Count commits on this thread's watched PostgreSQL connections; die right after commit ``kill_after``."""
    resolved_aliases = _resolve_aliases(aliases)
    targets = tuple(connections[alias] for alias in resolved_aliases)
    worker = DjangoWorker(targets, kill_after)

    def make_commit(pending: _PendingWrites, original_commit: Callable[[], Any]) -> Callable[[], Any]:
        def commit() -> Any:
            worker.refuse_if_dead()
            summary, site = pending.flush()
            result = original_commit()
            worker.committed(provenance=_commit_provenance(summary, site))
            return result

        return commit

    def make_rollback(pending: _PendingWrites, original_rollback: Callable[[], Any]) -> Callable[[], Any]:
        def rollback() -> Any:
            pending.clear()
            return original_rollback()

        return rollback

    def make_statement(
        pending: _PendingWrites,
    ) -> Callable[[Callable[..., Any], str, Any, bool, dict[str, Any]], Any]:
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

        return statement

    completed_normally = False
    try:
        with ExitStack() as stack:
            stack.enter_context(_watching_unobserved(worker, resolved_aliases))
            mp = stack.enter_context(pytest.MonkeyPatch.context())
            for target in targets:
                pending = _PendingWrites()
                stack.enter_context(target.execute_wrapper(make_statement(pending)))
                # Observe the effective method, including an adopter's instance
                # override. Restoring the dictionary key preserves its exact binding
                # or absence; setattr would leave a bound method shadowing the class.
                mp.setitem(vars(target), "commit", make_commit(pending, target.commit))
                mp.setitem(vars(target), "rollback", make_rollback(pending, target.rollback))
            yield worker
            completed_normally = True
    finally:
        if worker.dead:
            # A dead process's sessions end with it: advisory locks, session
            # settings and temporary tables must not survive into recovery, nor
            # into the next test when a history is rejected while its worker is dead.
            for target in targets:
                target.close()

    if fail_on_unobserved and completed_normally and worker.unobserved_commits:
        details = "; ".join(str(item) for item in worker.unobserved_commits)
        raise AssertionError(
            f"unobserved database commits escaped django_worker_killer (watching {list(resolved_aliases)!r}): "
            f"{details}. Pass database_aliases=... on django_host (or aliases=... on django_worker_killer) for "
            f"additional writable aliases, or avoid committing from background threads inside the transition"
        )
