"""
Django integration: a host built from Django's database layer.

Install with ``pip install "pytest-obligation[django]>=1,<2"`` and configure once per
test session::

    # conftest.py
    from pytest_obligation import configure
    from pytest_obligation.integrations.django import django_host

    configure(django_host(production_packages={"myapp"}))

What the host supplies:

* ``database_marks`` — pytest-django's ``django_db`` mark; transactional proofs
  get ``django_db(transaction=True)`` so they observe real commits;
* ``in_transaction`` — ``connection.in_atomic_block`` on the default connection;
* ``worker_killer`` — :func:`.commits.django_worker_killer`, counting commits on
  the calling thread's default connection;
* ``connection_scope`` — a racing thread's own connection, its lock waits bounded at
  half the race's deadline on PostgreSQL, closed on every exit;
* ``selection_inspectors`` — :class:`.selection.DjangoSelectionInspector` for
  QuerySet selections (PostgreSQL plans, replica reads, statement capture);
* ``frozen_clock`` — :func:`~pytest_obligation.integrations.clocks.time_machine_clock`;
* ``sweep_proofs`` — the lifecycle-state proofs (2b/2c), which read a QuerySet's
  WHERE clause and the model's ``choices``;
* ``publication_recorder`` — pass one for your queue (for example
  :func:`pytest_obligation.integrations.celery.celery_publications`); without one,
  every ``Lifecycle`` must say why its worker publishes nothing.

Beside the host, :mod:`~pytest_obligation.integrations.django.lock_order` ships a recorder
and a ``lock_order`` fixture that fail when two transactions lock the same tables in
opposite orders, which deadlock only under concurrency.
"""

import functools
from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any

from pytest_obligation.host import ConnectionCleanup, Host, PublicationBreaker, ReceiverBreaker
from pytest_obligation.integrations.clocks import time_machine_clock


def _database_marks(
    transactional: bool,
    *,
    serialized_rollback: bool = False,
    databases: tuple[str, ...] | None = None,
) -> list[Any]:
    import pytest

    kwargs: dict[str, Any] = {"transaction": transactional}
    if transactional and serialized_rollback:
        kwargs["serialized_rollback"] = True
    if databases is not None:
        kwargs["databases"] = list(databases)
    return [pytest.mark.django_db(**kwargs)]


def _in_transaction() -> bool:
    from django.db import connection

    return connection.in_atomic_block


#: The race deadline a racing thread's database waits are bounded from when the proof
#: that started it gives none, in seconds (FencedOwnership.race_timeout's default).
DEFAULT_RACE_TIMEOUT = 10.0


@contextmanager
def _connection_scope() -> Iterator[ConnectionCleanup]:
    """Own a racer's bounded connection and let its waiting thread end a stalled session.

    Lock waits use half the race deadline; SQL and idle transactions use the
    full deadline. The yielded cleanup releases row locks before a failed proof's
    teardown, even when the worker is still blocked in Python.
    """
    from pytest_obligation.host import race_timeout
    from pytest_obligation.integrations.django.worker_connections import (
        database_worker_connection,
        end_stalled_worker_sessions,
        worker_connection_wrapper,
    )

    declared = race_timeout()
    race = DEFAULT_RACE_TIMEOUT if declared is None else declared
    with database_worker_connection(
        lock_timeout_ms=int(race * 500),
        statement_timeout_ms=int(race * 1000),
        idle_in_transaction_timeout_ms=int(race * 1000),
    ):
        worker = worker_connection_wrapper()

        def cleanup() -> None:
            end_stalled_worker_sessions((worker,))

        yield cleanup


@contextmanager
def _commit_scope() -> Iterator[None]:
    """Deliver one task and its commit callbacks without poisoning an enclosing proof transaction."""
    from django.test import TestCase

    from pytest_obligation.integrations.django.owed_rows import worker_transaction

    with TestCase.captureOnCommitCallbacks(execute=True), worker_transaction():
        yield


def django_host(
    production_packages: Collection[str],
    *,
    replica_aliases: Collection[str] | Callable[[], Collection[str]] | None = None,
    database_aliases: Collection[str] | None = None,
    strict_commit_visibility: bool = False,
    ambient_context: Callable[[], object] | None = None,
    publication_recorder: Callable[[], AbstractContextManager[list[str]]] | None = None,
    publication_breaker: PublicationBreaker | None = None,
    receiver_breaker: ReceiverBreaker | None = None,
    lifecycle_proofs: bool = True,
    handoff_runner: Callable[[Callable[[], object]], None] | None = None,
    stop_exception: type[Exception] | None = None,
    serialized_rollback: bool = False,
    seeding_scope: Callable[[], AbstractContextManager[Any]] = nullcontext,
) -> Host:
    """
    A host for a Django project whose own code lives in ``production_packages``.

    ``database_aliases`` names the PostgreSQL aliases ``django_worker_killer``
    watches (defaults to all configured non-mirrored PostgreSQL aliases). Set
    ``strict_commit_visibility=True`` to fail when a transition commits on an
    unwatched alias or from a background thread.

    Bulk proof setup preserves each factory's transaction boundaries by default.
    Pass ``seeding_scope=transaction.atomic`` only for factories that allow batching
    and need neither independent commits nor on-commit visibility between rows.

    ``serialized_rollback`` is for a project whose migrations seed rows its code
    needs, as a CMS's root page, default site or root collection: every case that
    commits for real flushes the database afterwards, and the flush would delete
    them. With it, pytest-django restores the database's migrated contents after
    each such case (it needs the test database created in the session, not reused).
    """
    from pytest_obligation.integrations.django.callbacks import django_callback_breaker
    from pytest_obligation.integrations.django.commits import django_worker_killer
    from pytest_obligation.integrations.django.owed_cases import owed_row_cases, owed_row_gap_names
    from pytest_obligation.integrations.django.retry_budget import assert_selection_has_no_retry_budget
    from pytest_obligation.integrations.django.selection import DjangoSelectionInspector
    from pytest_obligation.integrations.django.selection_cases import selection_completeness_cases
    from pytest_obligation.models import ObligationContractDesignError

    resolved_aliases: tuple[str, ...] | None = None
    if database_aliases is not None:
        resolved_aliases = tuple(dict.fromkeys(database_aliases))
        if not resolved_aliases:
            raise ObligationContractDesignError("django_host database_aliases needs at least one database alias")

    sweep_proofs: tuple[Callable[[Any], None], ...] = ()
    if lifecycle_proofs:
        from pytest_obligation.integrations.django.lifecycle_states import TERMINAL_OBLIGATION_PROOFS

        sweep_proofs = TERMINAL_OBLIGATION_PROOFS
    if ambient_context is not None:
        from pytest_obligation.profiles.automatic_recovery import AMBIENT_CONTEXT_PROOFS

        # Supplying tenant context must enroll its proof, not silently lose it during migration.
        sweep_proofs += AMBIENT_CONTEXT_PROOFS
    worker_killer = (
        functools.partial(
            django_worker_killer,
            aliases=resolved_aliases,
            fail_on_unobserved=strict_commit_visibility,
        )
        if resolved_aliases is not None or strict_commit_visibility
        else django_worker_killer
    )
    return Host(
        production_packages=frozenset(production_packages),
        database_marks=functools.partial(
            _database_marks,
            serialized_rollback=serialized_rollback,
            databases=resolved_aliases,
        ),
        in_transaction=_in_transaction,
        worker_killer=worker_killer,
        callback_breaker=django_callback_breaker,
        connection_scope=_connection_scope,
        selection_inspectors=(DjangoSelectionInspector(replica_aliases=replica_aliases),),
        ambient_context=ambient_context,
        publication_recorder=publication_recorder,
        publication_breaker=publication_breaker,
        receiver_breaker=receiver_breaker,
        frozen_clock=time_machine_clock,
        sweep_proofs=sweep_proofs,
        owed_row_cases=owed_row_cases,
        selection_completeness_cases=selection_completeness_cases,
        assert_no_retry_budget=assert_selection_has_no_retry_budget,
        owed_row_gap_names=owed_row_gap_names,
        handoff_runner=handoff_runner,
        stop_exception=stop_exception,
        commit_scope=_commit_scope,
        seeding_scope=seeding_scope,
    )


__all__ = ["django_host"]
