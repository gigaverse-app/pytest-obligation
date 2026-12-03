"""Real PostgreSQL database fault and routing probes.

* :func:`fail_like_a_database_error` — rejects SQL at a per-identity poison
  seam so an open transaction aborts until its production owner rolls it back.
* :func:`suppress_updates_with_trigger` — installs a temporary PostgreSQL
  ``BEFORE UPDATE`` trigger returning ``NULL`` (0 rows updated, no SQL error)
  to catch code that assumes an ``UPDATE`` succeeded without checking row count.
* :func:`forbid_replica_reads` — fails if any query or ORM read-routing step
  touches a replica alias during a write, claim, or settlement path.
"""

import threading
import uuid
from collections.abc import Callable, Collection, Hashable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, DataError, connection, connections, router, transaction
from django.db.backends.postgresql.psycopg_any import sql
from django.db.backends.utils import CursorWrapper

from pytest_obligation.integrations.django.selection import _mirrored_aliases
from pytest_obligation.integrations.django.writes import require_postgresql
from pytest_obligation.models import ObligationContractDesignError
from pytest_obligation.poison import PoisonSwitch


def fail_like_a_database_error(refusals: PoisonSwitch, key: Hashable, message: str) -> None:
    """If armed, fail SQL before re-raising the switch's original poison or stop request.

    Do not open a savepoint here: the caller's production transaction must own
    recovery, otherwise this helper would conceal a missing isolation boundary.
    Unarmed identities neither query nor disturb the connection.
    """
    try:
        refusals.check(key, message)
    except Exception:
        require_postgresql(connection.alias, "database-error injection", "it probes transaction abortion")
        with connection.cursor() as cursor, pytest.raises(DataError):
            cursor.execute("SELECT 1 / 0")
        raise


@contextmanager
def suppress_updates_with_trigger(
    table: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
    when_sql: str | None = None,
) -> Iterator[Callable[[], int]]:
    """
    Install a temporary PostgreSQL ``BEFORE UPDATE`` trigger that returns ``NULL``.

    PostgreSQL silently skips the row update (0 rows affected, no SQL error),
    exposing claim or settlement paths that ignore ``rowcount == 0`` or
    trigger-suppressed writes. Yields a zero-argument callable returning how
    many times the trigger fired, including updates from other sessions and rolled-back attempts.
    To exercise worker connections, enter in autocommit so the installed trigger is visible.
    """
    require_postgresql(using, "trigger update suppression", "it installs a PL/pgSQL BEFORE UPDATE trigger")
    database = connections[using]
    token = uuid.uuid4().hex[:12]
    function_name = f"pytest_obligation_suppress_update_{token}"
    trigger_name = f"pytest_obligation_suppress_trg_{token}"
    sequence_name = f"pytest_obligation_suppressed_{token}"

    create_fn = sql.SQL(
        "CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN PERFORM nextval({sequence}::regclass); RETURN NULL; END; $$"
    ).format(fn=sql.Identifier(function_name), sequence=sql.Literal(sequence_name))

    if when_sql is not None:
        create_trg = sql.SQL(
            "CREATE TRIGGER {trg} BEFORE UPDATE ON {tbl} FOR EACH ROW WHEN (" + when_sql + ") EXECUTE FUNCTION {fn}()"
        ).format(trg=sql.Identifier(trigger_name), tbl=sql.Identifier(table), fn=sql.Identifier(function_name))
    else:
        create_trg = sql.SQL("CREATE TRIGGER {trg} BEFORE UPDATE ON {tbl} FOR EACH ROW EXECUTE FUNCTION {fn}()").format(
            trg=sql.Identifier(trigger_name), tbl=sql.Identifier(table), fn=sql.Identifier(function_name)
        )

    with transaction.atomic(using=using), database.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE SEQUENCE {}").format(sql.Identifier(sequence_name)))
        cursor.execute(create_fn)
        cursor.execute(create_trg)

    def suppressed_count() -> int:
        with database.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM {}").format(
                    sql.Identifier(sequence_name)
                )
            )
            return int(cursor.fetchone()[0])

    try:
        yield suppressed_count
    finally:
        with transaction.atomic(using=using), database.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP TRIGGER IF EXISTS {trg} ON {tbl}").format(
                    trg=sql.Identifier(trigger_name), tbl=sql.Identifier(table)
                )
            )
            cursor.execute(sql.SQL("DROP FUNCTION IF EXISTS {fn}()").format(fn=sql.Identifier(function_name)))
            cursor.execute(sql.SQL("DROP SEQUENCE IF EXISTS {}").format(sql.Identifier(sequence_name)))


# Django cursor wrappers are thread-local. Patch their shared execution entry point
# once while any scope is active, including on cursors opened before the probe.
_replica_scopes: dict[object, tuple[frozenset[str], str]] = {}
_replica_lock = threading.RLock()
_replica_hooks = ExitStack()


def _check_replica(alias: str, action: str) -> None:
    with _replica_lock:
        for aliases, label in _replica_scopes.values():
            if alias in aliases:
                raise AssertionError(f"{label}: {action} replica alias {alias!r}")


def _install_replica_hooks(stack: ExitStack) -> None:
    route = router.db_for_read

    def guarded_route(model: Any, **hints: Any) -> str:
        alias = route(model, **hints)
        _check_replica(alias, f"routed {model.__name__} to")
        return alias

    def guarded(method: Callable[..., Any]) -> Callable[..., Any]:
        def check(cursor: CursorWrapper, *args: Any, **kwargs: Any) -> Any:
            _check_replica(cursor.db.alias, "executed a query on")
            return method(cursor, *args, **kwargs)

        return check

    stack.enter_context(patch.object(router, "db_for_read", guarded_route))
    for name in ("execute", "executemany", "callproc"):
        stack.enter_context(patch.object(CursorWrapper, name, guarded(getattr(CursorWrapper, name))))


@contextmanager
def forbid_replica_reads(
    replica_aliases: Collection[str] | None = None,
    *,
    label: str = "write path",
) -> Iterator[None]:
    """Reject ORM read routing and SQL execution on the configured replicas across threads in this process."""
    aliases = frozenset(_mirrored_aliases() if replica_aliases is None else replica_aliases)
    if not aliases:
        raise ObligationContractDesignError(
            "forbid_replica_reads needs a replica alias; an empty set would pass vacuously"
        )
    unknown = aliases.difference(connections)
    if unknown:
        raise ObligationContractDesignError(f"unconfigured replica aliases: {sorted(unknown)}")
    token = object()
    with _replica_lock:
        if not _replica_scopes:
            with ExitStack() as installing:
                _install_replica_hooks(installing)
                _replica_hooks.enter_context(installing.pop_all())
        _replica_scopes[token] = (aliases, label)
    try:
        yield
    finally:
        with _replica_lock:
            del _replica_scopes[token]
            if not _replica_scopes:
                _replica_hooks.close()
