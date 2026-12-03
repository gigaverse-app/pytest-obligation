"""Poison reaches PostgreSQL; only the production owner's rollback repairs it."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest
from django.db import DatabaseError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext, override_settings

from pytest_obligation.host import current_host
from pytest_obligation.integrations.django import lifecycle_references as ref
from pytest_obligation.integrations.django.database_faults import (
    fail_like_a_database_error,
    forbid_replica_reads,
    suppress_updates_with_trigger,
)
from pytest_obligation.models import ObligationContractDesignError
from pytest_obligation.poison import PoisonedIdentity, PoisonSwitch, StopRequested, stop_requests

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("atomic", [False, True])
def test_armed_fault_preserves_exception_and_requires_the_callers_rollback(stop: bool, atomic: bool) -> None:
    switch = PoisonSwitch()
    error = (current_host().stop_exception or StopRequested) if stop else PoisonedIdentity
    with transaction.atomic() if atomic else nullcontext():
        with switch.poisoned("bad") as fired, stop_requests() if stop else nullcontext():
            with pytest.raises(error, match="original failure"):
                fail_like_a_database_error(switch, "bad", "original failure")
            assert fired() == 1
            with pytest.raises(DatabaseError) if atomic else nullcontext():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    assert cursor.fetchone() == (1,)
    # The caller's transaction boundary must restore service for the next identity.
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


def test_unarmed_identity_does_not_query_or_poison_the_connection() -> None:
    switch = PoisonSwitch()
    with switch.poisoned("bad") as fired, transaction.atomic(), CaptureQueriesContext(connection) as queries:
        fail_like_a_database_error(switch, "healthy", "must not fail")
        assert fired() == 0
        assert not queries


def test_suppress_updates_with_trigger_silently_drops_update_and_restores_on_exit() -> None:
    with ref.lifecycle_attempt_table():
        attempt = ref.LifecycleAttempt.objects.create(status=ref.Status.RUNNING)
        table = ref.LifecycleAttempt._meta.db_table
        with suppress_updates_with_trigger(table) as suppressed:
            updated = ref.LifecycleAttempt.objects.filter(pk=attempt.pk).update(status=ref.Status.COMPLETE)
            assert updated == 0
            assert suppressed() == 1
        attempt.refresh_from_db()
        assert attempt.status == ref.Status.RUNNING
        # Trigger is cleaned up on exit so subsequent updates succeed normally.
        assert ref.LifecycleAttempt.objects.filter(pk=attempt.pk).update(status=ref.Status.COMPLETE) == 1
        attempt.refresh_from_db()
        assert attempt.status == ref.Status.COMPLETE


def test_suppress_updates_with_trigger_honors_when_sql_predicate() -> None:
    with ref.lifecycle_attempt_table():
        attempt = ref.LifecycleAttempt.objects.create(status=ref.Status.RUNNING)
        table = ref.LifecycleAttempt._meta.db_table
        with suppress_updates_with_trigger(table, when_sql="NEW.status = 'complete'") as suppressed:
            assert ref.LifecycleAttempt.objects.filter(pk=attempt.pk).update(status=ref.Status.COMPLETE) == 0
            assert suppressed() == 1
            assert ref.LifecycleAttempt.objects.filter(pk=attempt.pk).update(status=ref.Status.REQUESTED) == 1
            assert suppressed() == 1
        attempt.refresh_from_db()
        assert attempt.status == ref.Status.REQUESTED


class _RouteReadsToReplica:
    def db_for_read(self, model: object, **hints: object) -> str:
        return "replica"


def test_forbid_replica_reads_blocks_replica_routing_and_allows_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(connections.databases, "replica", dict(connection.settings_dict))
    with ref.lifecycle_attempt_table():
        attempt = ref.LifecycleAttempt.objects.create(status=ref.Status.RUNNING)
        with override_settings(DATABASE_ROUTERS=[f"{__name__}._RouteReadsToReplica"]):
            with forbid_replica_reads(replica_aliases=("replica",), label="claim path"):
                # Explicit primary read passes.
                assert ref.LifecycleAttempt.objects.using("default").get(pk=attempt.pk).pk == attempt.pk
                # Unpinned read routed to replica fails immediately.
                with pytest.raises(AssertionError, match=r"claim path:.*routed.*replica"):
                    ref.LifecycleAttempt.objects.get(pk=attempt.pk)


def test_forbid_replica_reads_refuses_empty_replica_set() -> None:
    with pytest.raises(ObligationContractDesignError, match="pass vacuously"):
        with forbid_replica_reads(replica_aliases=()):
            pass


def test_replica_cursor_opened_by_worker_is_guarded() -> None:
    def read():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool, forbid_replica_reads(["default"]):
        with pytest.raises(AssertionError, match="executed a query on replica alias"):
            pool.submit(read).result()


def test_unknown_replica_alias_cannot_pass():
    with pytest.raises(ObligationContractDesignError, match="unconfigured replica"), forbid_replica_reads(["typo"]):
        pass


def test_suppressed_count_observes_rolled_back_worker_attempt():
    with ref.lifecycle_attempt_table():
        attempt = ref.LifecycleAttempt.objects.create(status=ref.Status.RUNNING)

        def update():
            try:
                with transaction.atomic():
                    assert ref.LifecycleAttempt.objects.filter(pk=attempt.pk).update(status=ref.Status.COMPLETE) == 0
                    transaction.set_rollback(True)
            finally:
                connections.close_all()

        with suppress_updates_with_trigger(ref.LifecycleAttempt._meta.db_table) as hits, ThreadPoolExecutor(1) as pool:
            assert hits() == 0
            pool.submit(update).result()
            assert hits() == 1
