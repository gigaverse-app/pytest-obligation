"""
Record row-lock acquisition order per transaction, and reject inconsistent orders.

Two code paths that lock the same tables in opposite orders deadlock only under
concurrency, which sequential tests never produce. This recorder needs no
concurrency: it watches the SQL each transaction issues, notes the order in
which tables are first row-locked (``SELECT ... FOR UPDATE``, ``UPDATE``,
``DELETE``), and turns every recorded transaction into "table A before table B"
edges. A cycle in that graph is a pair of transactions, or a longer ring of
them, that can deadlock each other, and the failure names a witness
transaction for each edge.

Contract: ``contracts/pytest_obligation/integrations/django/lock_order/savepoints/``.

Use :func:`record_lock_order` around production paths that share rows, or the
``lock_order`` pytest fixture, and finish with
:func:`assert_consistent_lock_order`. The fixture checks each test's
transactions against every sequence recorded earlier in the process
(:data:`LOCK_ORDER_LEDGER`), so two tests that each look fine on their own can
still be caught disagreeing. Register the fixture in a top-level ``conftest.py``::

    from pytest_obligation.integrations.django.lock_order import lock_order  # noqa: F401

What it sees, and what it does not:

* Outermost ``transaction.atomic()`` blocks, transactions opened with
  ``set_autocommit(False)`` or raw ``BEGIN`` / ``START TRANSACTION``, and
  single autocommit statements that lock more than one table (such as a
  multi-table ``WITH`` CTE or a locking ``JOIN``) on one database alias, on the
  thread that started recording. Release preserves acquired locks. Rollback to a
  savepoint preserves previously witnessed edges and restores locks held at entry; a block that fails to open (a nested
  ``durable=True``) is not counted; another alias's blocks are ignored.
* In SQL mode, only statements Django generates with quoted identifiers, which is what the
  ORM emits. Hand-written SQL is classified only when it quotes its tables
  (``FOR UPDATE OF`` may name an unquoted alias). Leading comments
  (sqlcommenter's, for one) are skipped as PostgreSQL skips them.
* A transaction or autocommit statement that locks one table records no order.
  Two tables are the smallest ordering.
* Only the tables of the locking statement's own query level: a subquery's rows
  are read, not locked, unless the subquery has its own ``FOR UPDATE``, whose
  locks are also included. Tables first locked by the same statement form an
  unordered group. PostgreSQL may execute independent CTEs in either order. A derived table (``FROM (SELECT ...)``)
  is not classified. String literals (``E''`` escapes too), dollar quotes and
  comments are skipped.
* A lock taken with ``SKIP LOCKED`` or ``NOWAIT`` never waits, so no edge leads
  into a table every lock of which in the transaction was taken that way.
* Exclusive row locks only in default ``mode="sql"``. Pass ``mode="pg_locks"``
  (or use the ``lock_order_pg_locks`` fixture) on PostgreSQL to observe every
  non-``AccessShareLock`` relation lock held in ``pg_locks`` after each
  statement inside a transaction on persistent user tables — including locks acquired by triggers,
  database functions, foreign-key checks, ``FOR SHARE``, ``LOCK TABLE``, and
  unquoted SQL. Each snapshot shows relation locks. It cannot identify individual
  locked rows or order multiple relations first seen in the same statement.
  Start recording before the transaction acquires its locks. Non-public table
  names include their schema so transactions on separate relations stay distinct.
* Cross-worker under ``pytest-xdist``: sequences accepted by
  :func:`recording_against_the_ledger` (and the ``lock_order`` /
  ``lock_order_pg_locks`` fixtures) are also forwarded through pytest test
  reports to the controller, which checks the merged lock-order graph at
  session end so opposite lock orders on different workers still fail the run.

The locking statements recorded in ``mode="sql"`` are PostgreSQL's
``FOR [NO KEY] UPDATE [OF ...]``, ``UPDATE [ONLY]``, ``DELETE FROM [ONLY]``,
``MERGE`` and ``INSERT ... ON CONFLICT DO UPDATE``. A plain ``INSERT`` locks
only the rows it creates, which no other transaction can see yet, so it is not
recorded in ``mode="sql"``; it can still wait on another transaction's
uncommitted row with the same unique key, and that wait is not recorded either.
"""

import re
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Literal, NamedTuple

import pytest
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.postgresql.psycopg_any import sql as pg_sql
from pydantic import PrivateAttr

from pytest_obligation.integrations._internal.postgres_sql import blank_literals_and_comments
from pytest_obligation.integrations._internal.postgres_sql import closing_parenthesis as _closing_parenthesis
from pytest_obligation.integrations.django.writes import leading_keyword, require_postgresql, statement_text
from pytest_obligation.lock_order import LockSequence, assert_consistent_lock_order, record_lock_sequences
from pytest_obligation.models import HarnessModel, MutableHarnessModel

LockOrderMode = Literal["sql", "pg_locks"]

_PG_LOCKS_QUERY = """
SELECT DISTINCT n.nspname,
       c.relname,
       pg_catalog.pg_table_is_visible(c.oid) AS is_visible
FROM pg_catalog.pg_locks l
JOIN pg_catalog.pg_class c ON c.oid = l.relation
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE l.pid = pg_catalog.pg_backend_pid()
  AND l.locktype = 'relation'
  AND l.granted
  AND c.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND l.mode <> 'AccessShareLock'
ORDER BY 1, 2
"""

_UPDATE_STRENGTH = r"(?:NO\s+KEY\s+)?UPDATE"
_ALL_STRENGTHS = rf"(?:{_UPDATE_STRENGTH}|(?:KEY\s+)?SHARE)"
_LOCKING_SELECT = re.compile(rf"\bFOR\s+{_UPDATE_STRENGTH}\b", re.IGNORECASE)
_PG_LOCKING_SELECT = re.compile(rf"\bFOR\s+{_ALL_STRENGTHS}\b", re.IGNORECASE)
_LOCK_OF = re.compile(rf'\bFOR\s+{_ALL_STRENGTHS}\s+OF\s+((?:(?:"[^"]+"|\w+)(?:\s*,\s*)?)+)', re.IGNORECASE)
_WITHOUT_WAITING = re.compile(r"\b(?:SKIP\s+LOCKED|NOWAIT)\b", re.IGNORECASE)
_NAME = re.compile(r"\"([^\"]+)\"|(\w+)")
#: A table in FROM or JOIN, with the alias the statement gives it, if any.
_TABLE_ALIAS = (
    r"(?:\s+(?:AS\s+)?(?!(?:ON|WHERE|INNER|LEFT|RIGHT|FULL|CROSS|JOIN|"
    r"GROUP|ORDER|LIMIT|FOR|USING|NATURAL|LATERAL|WINDOW|HAVING|UNION|EXCEPT|INTERSECT|OFFSET|FETCH)\b)"
    r'("[^"]+"|\w+))?'
)
_FROM_OR_JOIN = re.compile(r'\b(?:FROM|JOIN)\s+(?:ONLY\s+)?("[^"]+")' + _TABLE_ALIAS, re.IGNORECASE)
_IDENTIFIER = r'(?:"(?:[^"]|"")+"|[\w$]+)'
_PG_RELATION = rf"(?:{_IDENTIFIER}\s*\.\s*)?{_IDENTIFIER}"
_PG_RELATION_GROUPS = rf"(?:({_IDENTIFIER})\s*\.\s*)?({_IDENTIFIER})"
_PG_FROM_OR_JOIN = re.compile(
    rf"\b(?:FROM|JOIN)\s+(?:ONLY\s+)?{_PG_RELATION_GROUPS}(?![.\w$])" + _TABLE_ALIAS, re.IGNORECASE
)
_PG_LOCK_TABLE = re.compile(
    rf"LOCK\s+(?:TABLE\s+)?((?:(?:ONLY\s+)?{_PG_RELATION}\s*,\s*)*(?:ONLY\s+)?{_PG_RELATION})(?=\s|;|$)",
    re.IGNORECASE,
)
_PG_LOCK_TARGET = re.compile(rf"(?:ONLY\s+)?{_PG_RELATION_GROUPS}", re.IGNORECASE)
_UPDATE = re.compile(r"UPDATE\s+(?:ONLY\s+)?\"([^\"]+)\"", re.IGNORECASE)
_DELETE = re.compile(r"DELETE\s+FROM\s+(?:ONLY\s+)?\"([^\"]+)\"", re.IGNORECASE)
_MERGE = re.compile(r"MERGE\s+INTO\s+(?:ONLY\s+)?\"([^\"]+)\"", re.IGNORECASE)
_UPSERT = re.compile(r"INSERT\s+INTO\s+\"([^\"]+)\".*\bON\s+CONFLICT\b.*\bDO\s+UPDATE\b", re.IGNORECASE | re.DOTALL)
_PG_UPDATE = re.compile(rf"UPDATE\s+(?:ONLY\s+)?{_PG_RELATION_GROUPS}", re.IGNORECASE)
_PG_DELETE = re.compile(rf"DELETE\s+FROM\s+(?:ONLY\s+)?{_PG_RELATION_GROUPS}", re.IGNORECASE)
_PG_MERGE = re.compile(rf"MERGE\s+INTO\s+(?:ONLY\s+)?{_PG_RELATION_GROUPS}", re.IGNORECASE)
_PG_UPSERT = re.compile(
    rf"INSERT\s+INTO\s+{_PG_RELATION_GROUPS}.*\bON\s+CONFLICT\b.*\bDO\s+UPDATE\b", re.IGNORECASE | re.DOTALL
)
_SUBQUERY = re.compile(r"\(\s*SELECT\b", re.IGNORECASE)
_WITH = re.compile(r"WITH\s+(?:RECURSIVE\s+)?", re.IGNORECASE)
#: A common table expression up to its body's opening parenthesis:
#: ``name [(columns)] AS [NOT] [MATERIALIZED] (``.
_CTE_HEAD = re.compile(
    r"\s*(?:\"[^\"]+\"|\w+)\s*(?:\([^)]*\)\s*)?AS\s+(?:NOT\s+)?(?:MATERIALIZED\s+)?\(", re.IGNORECASE
)
_CTE_SEPARATOR = re.compile(r"\s*,")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_SAVEPOINT = re.compile(
    r"(SAVEPOINT|RELEASE(?:\s+SAVEPOINT)?|ROLLBACK\s+(?:(?:WORK|TRANSACTION)\s+)?TO(?:\s+SAVEPOINT)?)"
    r'\b\s*("(?:""|[^"])+"|[\w$]+)',
    re.IGNORECASE,
)


class RowLock(HarnessModel):
    """A table whose rows a statement locks, and whether it waits for a row another transaction holds."""

    table: str
    waits: bool = True


class _TableLock(NamedTuple):
    """Structured SQL lock target with optional schema qualification."""

    schema: str | None
    name: str
    waits: bool = True

    @property
    def identity(self) -> str:
        return self.name if self.schema is None or self.schema == "public" else f"{self.schema}.{self.name}"


class _HeldRelation(NamedTuple):
    """One persistent user relation currently locked in PostgreSQL ``pg_locks``."""

    schema: str
    name: str
    visible: bool

    @property
    def identity(self) -> str:
        # Public relations keep their unquoted relname so sql and pg_locks modes share one identity.
        return self.name if self.schema == "public" else f"{self.schema}.{self.name}"

    def matches(self, schema: str | None, name: str) -> bool:
        if self.name != name:
            return False
        return self.schema == schema if schema is not None else self.visible


def locked_tables(sql: str) -> tuple[str, ...]:
    """Tables whose rows this statement locks, in the order the statement names them."""
    return _distinct([lock.table for lock in row_locks(sql)])


def row_locks(sql: str) -> tuple[RowLock, ...]:
    """
    Each classified row lock in SQL text order, with whether it waits.

    ``SKIP LOCKED`` and ``NOWAIT`` never wait for a lock another transaction
    holds, so a transaction taking one cannot be the one a deadlock leaves waiting.
    """
    return tuple(
        RowLock(table=lock.identity, waits=lock.waits)
        for lock in _locks(blank_literals_and_comments(statement_text(sql)))
    )


def _locks(text: str, *, pg_locks: bool = False) -> list[_TableLock]:
    if pg_locks and (explicit := _PG_LOCK_TABLE.match(text)):
        waits = not re.search(r"\bNOWAIT\s*;?\s*$", text[explicit.end() :], re.IGNORECASE)
        return [
            _TableLock(schema=_unquoted(schema) if schema else None, name=_unquoted(name), waits=waits)
            for schema, name in _PG_LOCK_TARGET.findall(explicit[1])
        ]
    if _WITH.match(text):
        return _locked_by_ctes(text, pg_locks=pg_locks)
    subqueries = [lock for body in _subquery_bodies(text) for lock in _locks(body, pg_locks=pg_locks)]
    dml_patterns = (_PG_UPDATE, _PG_DELETE, _PG_MERGE, _PG_UPSERT) if pg_locks else (_UPDATE, _DELETE, _MERGE, _UPSERT)
    for pattern in dml_patterns:
        if match := pattern.match(text):
            if pg_locks:
                schema, name = match.group(1), match.group(2)
                return [*subqueries, _TableLock(schema=_unquoted(schema) if schema else None, name=_unquoted(name))]
            # The conflicting row in an upsert or targeted DML row waits on another transaction's lock.
            return [*subqueries, _TableLock(schema=None, name=match.group(1))]
    top_level = _outside_parentheses(text)
    locking_select = _PG_LOCKING_SELECT if pg_locks else _LOCKING_SELECT
    if not locking_select.search(top_level):
        return subqueries
    waits = not _WITHOUT_WAITING.search(top_level)
    if pg_locks:
        relations = [
            (_unquoted(schema) if schema else None, _unquoted(name), _unquoted(alias) if alias else "")
            for schema, name, alias in _PG_FROM_OR_JOIN.findall(top_level)
        ]
    else:
        relations = [
            (None, _unquoted(name), _unquoted(alias) if alias else "")
            for name, alias in _FROM_OR_JOIN.findall(top_level)
        ]
    if scoped := _LOCK_OF.search(top_level):
        by_alias = {name: (schema, name) for schema, name, _ in relations} | {
            alias or name: (schema, name) for schema, name, alias in relations
        }
        named = [quoted or bare.translate(_ASCII_LOWER) for quoted, bare in _NAME.findall(scoped.group(1))]
        chosen = [by_alias.get(name, (None, name)) for name in named]
    else:
        chosen = [(schema, name) for schema, name, _ in relations]
    seen: list[tuple[str | None, str]] = []
    for target in chosen:
        if target not in seen:
            seen.append(target)
    return [*subqueries, *(_TableLock(schema=schema, name=name, waits=waits) for schema, name in seen)]


def _unquoted(name: str) -> str:
    return name[1:-1].replace('""', '"') if name.startswith('"') else name.translate(_ASCII_LOWER)


def _subquery_bodies(text: str) -> list[str]:
    """Every parenthesised ``SELECT`` at this level, whose own ``FOR UPDATE`` locks rows too."""
    bodies, position = [], 0
    for opening in _SUBQUERY.finditer(text):
        if opening.start() < position:
            continue
        start = opening.start() + 1
        end = _closing_parenthesis(text, start)
        bodies.append(text[start:end].strip())
        position = end
    return bodies


def _locked_by_ctes(text: str, *, pg_locks: bool) -> list[_TableLock]:
    """A ``WITH`` statement: each common table expression's locks in order, then the statement they feed."""
    with_clause = _WITH.match(text)
    assert with_clause is not None
    locked: list[_TableLock] = []
    position = with_clause.end()
    while head := _CTE_HEAD.match(text, position):
        end = _closing_parenthesis(text, head.end())
        locked.extend(_locks(text[head.end() : end].strip(), pg_locks=pg_locks))
        position = end + 1
        comma = _CTE_SEPARATOR.match(text, position)
        if comma is None:
            break
        position = comma.end()
    locked.extend(_locks(text[position:].strip(), pg_locks=pg_locks))
    return locked


def _distinct(tables: Iterable[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for table in tables:
        if table not in seen:
            seen.append(table)
    return tuple(seen)


def _outside_parentheses(sql: str) -> str:
    """The statement's own query level: every parenthesised group (a subquery, a JOIN's ON) blanked out."""
    depth, kept, quoted = 0, [], False
    for character in sql:
        if character == '"':
            quoted = not quoted
        if quoted or character == '"':
            kept.append(character if depth == 0 else " ")
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(depth - 1, 0)
        elif depth == 0:
            kept.append(character)
            continue
        kept.append(" ")
    return "".join(kept)


#: Sequences recorded by the ``lock_order`` fixture in this process, so a later
#: test's transactions are checked against earlier ones.
LOCK_ORDER_LEDGER: list[LockSequence] = []
_DEFAULT_LEDGER = LOCK_ORDER_LEDGER


def _postgres_transaction_status(database: BaseDatabaseWrapper) -> int:
    """PostgreSQL driver transaction status (0=IDLE, 1=ACTIVE, 2=INTRANS, 3=INERROR)."""
    raw = getattr(database, "connection", None)
    info = getattr(raw, "info", None)
    status = getattr(info, "transaction_status", 0)
    return int(status) if isinstance(status, int) else 0


def _postgres_in_transaction(database: BaseDatabaseWrapper) -> bool:
    """Whether a PostgreSQL driver connection currently has an open server-side transaction."""
    return _postgres_transaction_status(database) != 0


def _held_relation_locks(database: BaseDatabaseWrapper) -> tuple[_HeldRelation, ...]:
    """Non-read relation locks currently held by this backend in PostgreSQL ``pg_locks``."""
    raw = database.connection
    assert raw is not None, "an executing Django statement must have an open PostgreSQL connection"
    with raw.cursor() as cursor:
        cursor.execute(_PG_LOCKS_QUERY)
        return tuple(
            _HeldRelation(schema=schema, name=name, visible=bool(visible))
            for schema, name, visible in cursor.fetchall()
        )


class LockOrderRecorder(MutableHarnessModel):
    """Observe first acquisitions between statements in the same server transaction."""

    label: str
    using: str = DEFAULT_DB_ALIAS
    mode: LockOrderMode = "sql"
    sequences: list[LockSequence] = []
    # Only acquisitions still held can precede a later lock. Savepoints index this history.
    _held: list[tuple[RowLock, ...]] = PrivateAttr(default_factory=list)
    _savepoints: list[tuple[str, int]] = PrivateAttr(default_factory=list)
    _thread: int = PrivateAttr(default_factory=threading.get_ident)

    def _record_held(self) -> None:
        tables: list[str] = []
        waited: set[str] = set()
        groups: list[frozenset[str]] = []
        for locks in self._held:
            new_tables = _distinct(lock.table for lock in locks if lock.table not in tables)
            tables.extend(new_tables)
            waited.update(lock.table for lock in locks if lock.waits)
            if len(new_tables) > 1:
                groups.append(frozenset(new_tables))
        if len(tables) > 1:
            self.sequences.append(
                LockSequence(
                    label=self.label,
                    tables=tuple(tables),
                    without_waiting=frozenset(tables) - waited,
                    unordered_groups=tuple(groups),
                )
            )

    def finish(self) -> None:
        self._record_held()
        self._held.clear()
        self._savepoints.clear()

    def _savepoint(self, command: str, identifier: str) -> None:
        name = _unquoted(identifier)
        # PostgreSQL clips identifiers at its byte limit on a character boundary.
        limit = connections[self.using].ops.max_name_length()
        name = name.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
        if command == "SAVEPOINT":
            self._savepoints.append((name, len(self._held)))
            return
        # The newest matching savepoint shadows any earlier one with the same name.
        index = next((i for i in reversed(range(len(self._savepoints))) if self._savepoints[i][0] == name), -1)
        if command == "ROLLBACK":
            offset = self._savepoints[index][1] if index >= 0 else 0
            if len(self._held) > offset:
                self._record_held()
                del self._held[offset:]
            del self._savepoints[index + 1 :]
        else:
            del self._savepoints[max(0, index) :]

    def _observe_pg_locks(self, database: BaseDatabaseWrapper, text: str) -> tuple[RowLock, ...]:
        if _postgres_transaction_status(database) != 2:
            return tuple(
                RowLock(table=lock.identity, waits=lock.waits)
                for lock in _locks(blank_literals_and_comments(statement_text(text)), pg_locks=True)
            )
        held_now = _held_relation_locks(database)
        if not held_now:
            return ()
        known = {lock.table for step in self._held for lock in step}
        already_waiting = {lock.table for step in self._held for lock in step if lock.waits}
        # Fast path: every held relation is already recorded as waiting, so SQL scanning cannot change state.
        if all(rel.identity in already_waiting for rel in held_now):
            return ()
        sql_locks = _locks(blank_literals_and_comments(statement_text(text)), pg_locks=True)
        non_waiting = [(lock.schema, lock.name) for lock in sql_locks if not lock.waits]
        waiting = [(lock.schema, lock.name) for lock in sql_locks if lock.waits]
        observed: list[RowLock] = []
        for rel in held_now:
            identity = rel.identity
            if identity in already_waiting:
                continue
            is_waiting = any(rel.matches(schema, name) for schema, name in waiting)
            is_non_waiting = any(rel.matches(schema, name) for schema, name in non_waiting)
            # A later waiting acquisition clears the exemption from an earlier SKIP LOCKED / NOWAIT.
            if identity not in known or is_waiting:
                observed.append(RowLock(table=identity, waits=is_waiting or not is_non_waiting))
        return tuple(observed)

    def __call__(
        self,
        execute: Callable[[str, Any, bool, dict[str, Any]], Any],
        sql: Any,
        params: Any,
        many: bool,
        context: dict[str, Any],
    ) -> Any:
        if threading.get_ident() != self._thread:
            return execute(sql, params, many, context)
        database = connections[self.using]
        text = sql.as_string(database.connection) if isinstance(sql, pg_sql.Composable) else sql
        keyword = leading_keyword(text)
        if keyword in ("SAVEPOINT", "ROLLBACK", "RELEASE"):
            command = _SAVEPOINT.match(blank_literals_and_comments(statement_text(text)))
            if command is not None:
                result = execute(sql, params, many, context)
                self._savepoint(keyword, command[2])
                return result
        if keyword in ("COMMIT", "ROLLBACK", "END", "ABORT"):
            try:
                return execute(sql, params, many, context)
            finally:
                self.finish()
        result = execute(sql, params, many, context)
        locks = self._observe_pg_locks(database, text) if self.mode == "pg_locks" else row_locks(text)
        if locks:
            self._held.append(locks)
            if database.get_autocommit() and not _postgres_in_transaction(database):
                self.finish()
        return result


@contextmanager
def record_lock_order(
    label: str, using: str = DEFAULT_DB_ALIAS, *, mode: LockOrderMode = "sql"
) -> Iterator[LockOrderRecorder]:
    """Record successful statements until the owning connection commits or rolls back.

    A Django atomic block inside a manual transaction only releases a savepoint.
    Observing the connection's boundaries keeps its locks with that outer transaction.
    Pass ``mode="pg_locks"`` on PostgreSQL to snapshot real held locks from
    ``pg_locks`` after each statement (catching triggers, functions, FK parent
    locks, ``FOR SHARE``, ``LOCK TABLE``, and unquoted SQL).
    """
    if mode == "pg_locks":
        require_postgresql(using, "pg_locks lock-order recording", "it queries PostgreSQL pg_locks")
        recorder = LockOrderRecorder(label=label, using=using, mode=mode)
    elif mode == "sql":
        recorder = LockOrderRecorder(label=label, using=using)
    else:
        raise ValueError(f"unknown lock-order mode {mode!r}")
    target = connections[using]
    original_set_autocommit = target.set_autocommit

    def boundary(method: Callable[[], None]) -> Callable[[], None]:
        def finish() -> None:
            try:
                method()
            finally:
                recorder.finish()

        return finish

    def set_autocommit(autocommit: bool, force_begin_transaction_with_broken_autocommit: bool = False) -> Any:
        result = original_set_autocommit(autocommit, force_begin_transaction_with_broken_autocommit)
        if autocommit:
            recorder.finish()
        return result

    with pytest.MonkeyPatch.context() as mp, target.execute_wrapper(recorder):
        mp.setitem(vars(target), "commit", boundary(target.commit))
        mp.setitem(vars(target), "rollback", boundary(target.rollback))
        mp.setitem(vars(target), "set_autocommit", set_autocommit)
        try:
            yield recorder
        finally:
            recorder.finish()


@contextmanager
def recording_against_the_ledger(
    label: str, using: str = DEFAULT_DB_ALIAS, *, mode: LockOrderMode = "sql"
) -> Iterator[LockOrderRecorder]:
    """
    Record, then check what was recorded against every sequence recorded before it.

    A later test that reverses an earlier one fails, naming both. Only sequences
    that pass join :data:`LOCK_ORDER_LEDGER` (and are forwarded to the pytest
    controller for cross-xdist validation): a rejected cycle kept there would
    fail every later test that checks against it.
    """
    with record_lock_order(label, using, mode=mode) as recorder:
        yield recorder
    if not recorder.sequences:
        return
    assert_consistent_lock_order([*LOCK_ORDER_LEDGER, *recorder.sequences])
    LOCK_ORDER_LEDGER.extend(recorder.sequences)
    if LOCK_ORDER_LEDGER is _DEFAULT_LEDGER:
        record_lock_sequences(recorder.sequences)


@pytest.fixture
def lock_order(request: pytest.FixtureRequest) -> Iterator[LockOrderRecorder]:
    """
    Record this test's row-lock order and check it against every sequence recorded so far.

    Opt in from any test that drives a production path sharing rows with other
    production paths; the check runs when the test finishes and merges across
    ``pytest-xdist`` workers at session end.
    """
    with recording_against_the_ledger(request.node.nodeid) as recorder:
        yield recorder


@pytest.fixture
def lock_order_pg_locks(request: pytest.FixtureRequest) -> Iterator[LockOrderRecorder]:
    """
    Like :func:`lock_order`, using PostgreSQL ``pg_locks`` snapshots after each statement.

    Catches locks invisible to SQL text classification — triggers, database
    functions, foreign-key parent checks, ``FOR SHARE``, ``LOCK TABLE``, and
    unquoted SQL — and merges across ``pytest-xdist`` workers at session end.
    """
    with recording_against_the_ledger(request.node.nodeid, mode="pg_locks") as recorder:
        yield recorder
