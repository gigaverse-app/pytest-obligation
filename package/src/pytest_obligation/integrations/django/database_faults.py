"""Real PostgreSQL database fault and routing probes.

* :func:`fail_like_a_database_error` — rejects SQL at a per-identity poison
  seam so an open transaction aborts until its production owner rolls it back.
* :func:`suppress_updates_with_trigger` — installs a temporary PostgreSQL
  ``BEFORE UPDATE`` trigger returning ``NULL`` (0 rows updated, no SQL error)
  to catch code that assumes an ``UPDATE`` succeeded without checking row count.
* :func:`forbid_replica_reads` — fails if any query or ORM read-routing step
  touches a replica alias during a write, claim, or settlement path.
"""

import uuid
from collections.abc import Callable, Collection, Hashable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

import pytest
from django.db import DEFAULT_DB_ALIAS, DataError, connection, connections, router
from django.db.backends.postgresql.psycopg_any import sql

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
    many row updates the trigger suppressed.
    """
    require_postgresql(using, "trigger update suppression", "it installs a PL/pgSQL BEFORE UPDATE trigger")
    database = connections[using]
    token = uuid.uuid4().hex[:12]
    function_name = f"pytest_obligation_suppress_update_{token}"
    trigger_name = f"pytest_obligation_suppress_trg_{token}"
    guc_name = f"pytest_obligation.suppressed_{token}"

    create_fn = sql.SQL(
        "CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "DECLARE n integer; "
        "BEGIN "
        "  n := COALESCE(NULLIF(current_setting({guc}, true), ''), '0')::integer; "
        "  PERFORM set_config({guc}, (n + 1)::text, false); "
        "  RETURN NULL; "
        "END; $$"
    ).format(fn=sql.Identifier(function_name), guc=sql.Literal(guc_name))

    if when_sql is not None:
        create_trg = sql.SQL(
            "CREATE TRIGGER {trg} BEFORE UPDATE ON {tbl} FOR EACH ROW WHEN (" + when_sql + ") EXECUTE FUNCTION {fn}()"
        ).format(trg=sql.Identifier(trigger_name), tbl=sql.Identifier(table), fn=sql.Identifier(function_name))
    else:
        create_trg = sql.SQL("CREATE TRIGGER {trg} BEFORE UPDATE ON {tbl} FOR EACH ROW EXECUTE FUNCTION {fn}()").format(
            trg=sql.Identifier(trigger_name), tbl=sql.Identifier(table), fn=sql.Identifier(function_name)
        )

    with database.cursor() as cursor:
        cursor.execute("SELECT set_config(%s, '0', false)", [guc_name])
        cursor.execute(create_fn)
        cursor.execute(create_trg)

    def suppressed_count() -> int:
        with database.cursor() as cursor:
            cursor.execute("SELECT COALESCE(NULLIF(current_setting(%s, true), ''), '0')::integer", [guc_name])
            row = cursor.fetchone()
            return int(row[0]) if row is not None else 0

    try:
        yield suppressed_count
    finally:
        with database.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP TRIGGER IF EXISTS {trg} ON {tbl}").format(
                    trg=sql.Identifier(trigger_name), tbl=sql.Identifier(table)
                )
            )
            cursor.execute(sql.SQL("DROP FUNCTION IF EXISTS {fn}()").format(fn=sql.Identifier(function_name)))
            cursor.execute("SELECT set_config(%s, '', false)", [guc_name])


@contextmanager
def forbid_replica_reads(
    replica_aliases: Collection[str] | None = None,
    *,
    label: str = "write path",
) -> Iterator[None]:
    """
    Fail immediately if any query executes on, or ORM read routing selects, a replica alias.

    When ``replica_aliases`` is omitted, every alias whose ``TEST`` settings
    declare a ``MIRROR`` is watched. At least one replica alias must exist so
    the guard cannot pass vacuously when no replica is configured.
    """
    aliases = frozenset(_mirrored_aliases() if replica_aliases is None else replica_aliases)
    if not aliases:
        raise ObligationContractDesignError(
            "forbid_replica_reads requires at least one replica alias (pass replica_aliases= or configure "
            "TEST.MIRROR in DATABASES); without one, the guard would pass vacuously"
        )

    def make_wrapper(alias: str) -> Callable[..., Any]:
        def guard(
            execute: Callable[[str, Any, bool, dict[str, Any]], Any],
            statement: str,
            params: Any,
            many: bool,
            context: dict[str, Any],
        ) -> Any:
            snippet = " ".join(str(statement).split())[:140]
            raise AssertionError(
                f"{label}: executed a query on replica alias {alias!r}; write, claim, and settlement paths "
                f"must read from the primary connection ({snippet!r})"
            )

        return guard

    original_db_for_read = router.db_for_read

    def guarded_db_for_read(model: Any, **hints: Any) -> str:
        chosen = original_db_for_read(model, **hints)
        if chosen in aliases:
            raise AssertionError(
                f"{label}: router.db_for_read routed {model.__name__} to replica alias {chosen!r}; "
                f"write, claim, and settlement paths must read from the primary connection"
            )
        return chosen

    with ExitStack() as stack:
        mp = stack.enter_context(pytest.MonkeyPatch.context())
        mp.setattr(router, "db_for_read", guarded_db_for_read)
        for alias in sorted(aliases):
            if alias in connections:
                stack.enter_context(connections[alias].execute_wrapper(make_wrapper(alias)))
        yield
