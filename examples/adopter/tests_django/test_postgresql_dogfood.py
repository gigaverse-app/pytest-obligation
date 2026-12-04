"""PostgreSQL adopter proofs dogfooding crash-during-recovery, pg_locks lock order, and SQL interleaving."""

from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import pytest

# The repository's non-Django action collects examples/adopter without Django installed.
pytest.importorskip("django")

from adopter_app import pg_outbox  # noqa: E402
from django.db import connection, transaction  # noqa: E402

from pytest_obligation import (  # noqa: E402
    CallableDelivery,
    FencedOwnership,
    HandoffHistory,
    HistoriesDiverged,
    SupersededSnapshot,
)
from pytest_obligation.crash_histories import assert_crash_at_every_commit_converges  # noqa: E402
from pytest_obligation.host import hosted  # noqa: E402
from pytest_obligation.integrations.django import django_host  # noqa: E402
from pytest_obligation.integrations.django.lock_order import (  # noqa: E402
    LockOrderRecorder,
    assert_consistent_lock_order,
    record_lock_order,
)
from pytest_obligation.integrations.django.mvcc_probes import django_sql_interleaver  # noqa: E402
from pytest_obligation.profiles.bounded_ownership import assert_claim_is_exclusive_across_connections  # noqa: E402
from pytest_obligation.profiles.eventual_convergence import assert_concurrent_supersede_does_not_write  # noqa: E402


@pytest.fixture
def dogfood_tables(transactional_db: None) -> None:
    """Ensure the adopter's PostgreSQL tables and audit trigger exist and start empty."""
    with connection.cursor() as cursor:
        for statement in pg_outbox.SCHEMA_SQL:
            cursor.execute(statement)
        cursor.execute("TRUNCATE adopter_dogfood_audit, adopter_dogfood_items RESTART IDENTITY CASCADE")


def _item_status(item_id: int) -> str:
    with connection.cursor() as cursor:
        cursor.execute("SELECT status FROM adopter_dogfood_items WHERE id = %s", [item_id])
        row = cursor.fetchone()
        assert row is not None
        return str(row[0])


def test_crash_during_recovery_converges_when_reclaim_is_idempotent(dogfood_tables: None) -> None:
    delivered: set[int] = set()
    delivery = CallableDelivery(
        name="reclaiming outbox worker",
        recover=partial(pg_outbox.run_outbox_recovery, delivered, reclaim_claiming=True),
    )

    def observe_item(tag: str) -> tuple[str, int]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id, status FROM adopter_dogfood_items WHERE name = %s", [tag])
            row = cursor.fetchone()
            if row is None:
                return ("missing", 0)
            return (str(row[1]), 1 if int(row[0]) in delivered else 0)

    history = HandoffHistory(
        name="durable outbox with crash-safe recovery",
        arrange=lambda: f"item-{uuid4().hex[:8]}",
        transition=pg_outbox.admit_item,
        observe=observe_item,
        expected=("done", 1),
        crash_recovery=True,
    )
    with hosted(django_host(production_packages={"adopter_app"})):
        assert_crash_at_every_commit_converges(delivery, history)


def test_crash_during_recovery_detects_stranded_claim(dogfood_tables: None) -> None:
    delivered: set[int] = set()
    delivery = CallableDelivery(
        name="non-reclaiming outbox worker",
        recover=partial(pg_outbox.run_outbox_recovery, delivered, reclaim_claiming=False),
    )

    def observe_item(tag: str) -> str:
        with connection.cursor() as cursor:
            cursor.execute("SELECT status FROM adopter_dogfood_items WHERE name = %s", [tag])
            row = cursor.fetchone()
            return "missing" if row is None else str(row[0])

    history = HandoffHistory(
        name="outbox whose recovery strands claimed rows",
        arrange=lambda: f"stranded-{uuid4().hex[:8]}",
        transition=pg_outbox.admit_item,
        observe=observe_item,
        expected="done",
        crash_recovery=True,
    )
    with hosted(django_host(production_packages={"adopter_app"})), pytest.raises(HistoriesDiverged) as raised:
        assert_crash_at_every_commit_converges(delivery, history)
    assert "worker died after commit 1; recovery died after commit 1" in str(raised.value)


def test_pg_locks_admission_path_order(dogfood_tables: None, lock_order_pg_locks: LockOrderRecorder) -> None:
    """First cross-worker lock-order test: items -> trigger-locked audit."""
    item_id = pg_outbox.insert_item("lock-path-1")
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("UPDATE adopter_dogfood_items SET status = 'claiming' WHERE id = %s", [item_id])
        cursor.execute("INSERT INTO adopter_dogfood_audit (item_id, event) VALUES (%s, 'claimed')", [item_id])
    assert lock_order_pg_locks.sequences, "expected pg_locks to capture items -> audit lock sequence"


def test_pg_locks_settlement_path_order(dogfood_tables: None, lock_order_pg_locks: LockOrderRecorder) -> None:
    """Second cross-worker lock-order test: same items -> audit order verified across xdist workers."""
    item_id = pg_outbox.insert_item("lock-path-2", status="claiming")
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("UPDATE adopter_dogfood_items SET status = 'done' WHERE id = %s", [item_id])
        cursor.execute("INSERT INTO adopter_dogfood_audit (item_id, event) VALUES (%s, 'settled')", [item_id])
    assert lock_order_pg_locks.sequences, "expected pg_locks to capture items -> audit lock sequence"


def test_pg_locks_detects_trigger_lock_order_inversion(dogfood_tables: None) -> None:
    """pg_locks catches a deadlock cycle where one edge comes from a PostgreSQL trigger."""
    item_id = pg_outbox.insert_item("trigger-cycle")
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO adopter_dogfood_audit (item_id, event) VALUES (%s, 'init')", [item_id])

    with record_lock_order("trigger path", mode="pg_locks") as recorder:
        # Path A: only mentions adopter_dogfood_items in SQL; the AFTER UPDATE trigger locks adopter_dogfood_audit.
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT id FROM adopter_dogfood_items WHERE id = %s FOR UPDATE", [item_id])
            cursor.execute("UPDATE adopter_dogfood_items SET status = 'claiming' WHERE id = %s", [item_id])
        # Path B: locks adopter_dogfood_audit first, then adopter_dogfood_items -> opposite lock order!
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("UPDATE adopter_dogfood_audit SET event = 'reviewed' WHERE item_id = %s", [item_id])
            cursor.execute("UPDATE adopter_dogfood_items SET name = 'updated' WHERE id = %s", [item_id])

    with pytest.raises(AssertionError):
        assert_consistent_lock_order(recorder.sequences)


def _build_claim_ownership(*, use_row_lock: bool) -> FencedOwnership:
    def make_claimable() -> int:
        return pg_outbox.insert_item(f"claim-{uuid4().hex[:8]}")

    def claim() -> tuple[int, UUID] | None:
        token = uuid4()
        lease_until = datetime.now(UTC) + timedelta(minutes=5)
        with transaction.atomic(), connection.cursor() as cursor:
            if use_row_lock:
                cursor.execute(
                    "SELECT id FROM adopter_dogfood_items WHERE status = 'pending' "
                    "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"
                )
            else:
                # Broken check-then-act: reads without locking, then updates on a separate statement.
                cursor.execute("SELECT id FROM adopter_dogfood_items WHERE status = 'pending' ORDER BY id LIMIT 1")
            row = cursor.fetchone()
            if row is None:
                return None
            item_id = int(row[0])
            cursor.execute(
                "UPDATE adopter_dogfood_items SET status = 'claiming', owner_token = %s, lease_until = %s WHERE id = %s",
                [token, lease_until, item_id],
            )
            return item_id, token

    def fenced_write(item_id: int, token: UUID) -> bool:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE adopter_dogfood_items SET status = 'done' WHERE id = %s AND owner_token = %s",
                [item_id, token],
            )
            return cursor.rowcount == 1

    def renew_lease(item_id: int, token: UUID) -> bool:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE adopter_dogfood_items SET lease_until = %s WHERE id = %s AND owner_token = %s",
                [datetime.now(UTC) + timedelta(minutes=5), item_id, token],
            )
            return cursor.rowcount == 1

    def expire_lease(item_id: int) -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE adopter_dogfood_items SET lease_until = %s WHERE id = %s",
                [datetime.now(UTC) - timedelta(minutes=5), item_id],
            )

    def reclaim_stalled(item_id: int) -> str | None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE adopter_dogfood_items SET status = 'pending', owner_token = NULL "
                "WHERE id = %s AND status = 'claiming' AND lease_until < %s",
                [item_id, datetime.now(UTC)],
            )
            return "reclaimed" if cursor.rowcount == 1 else None

    return FencedOwnership(
        name="adopter_dogfood_items claim",
        make_claimable=make_claimable,
        claim=claim,
        fenced_write=fenced_write,
        renew_lease=renew_lease,
        expire_lease=expire_lease,
        reclaim_stalled=reclaim_stalled,
        observe=_item_status,
        claim_interleaver=django_sql_interleaver(
            match=lambda sql: "SELECT id FROM adopter_dogfood_items" in sql,
            when="after",
        ),
    )


def test_deterministic_sql_interleaver_for_profile_b_claim(dogfood_tables: None) -> None:
    """Profile B claim_interleaver passes for FOR UPDATE SKIP LOCKED and deterministically fails check-then-act."""
    assert_claim_is_exclusive_across_connections(_build_claim_ownership(use_row_lock=True))
    with pytest.raises(AssertionError):
        assert_claim_is_exclusive_across_connections(_build_claim_ownership(use_row_lock=False))


def _build_snapshot(*, fenced: bool) -> SupersededSnapshot:
    item_id = pg_outbox.insert_item("initial")

    def supersede() -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE adopter_dogfood_items SET name = 'editor-choice', version = version + 1 WHERE id = %s",
                [item_id],
            )

    def run_with_snapshot(target_id: int) -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT name, version FROM adopter_dogfood_items WHERE id = %s", [target_id])
            row = cursor.fetchone()
            assert row is not None
            seen_version = int(row[1])
            if fenced:
                cursor.execute(
                    "UPDATE adopter_dogfood_items SET name = 'worker-stale', version = version + 1 "
                    "WHERE id = %s AND version = %s",
                    [target_id, seen_version],
                )
            else:
                cursor.execute(
                    "UPDATE adopter_dogfood_items SET name = 'worker-stale' WHERE id = %s",
                    [target_id],
                )

    def observe() -> str:
        with connection.cursor() as cursor:
            cursor.execute("SELECT name FROM adopter_dogfood_items WHERE id = %s", [item_id])
            row = cursor.fetchone()
            assert row is not None
            return str(row[0])

    return SupersededSnapshot(
        name="adopter_dogfood_items concurrent supersede",
        take_snapshot=lambda: item_id,
        supersede=supersede,
        run_with_snapshot=run_with_snapshot,
        observe=observe,
        interleave_supersede=django_sql_interleaver(
            match=lambda sql: "SELECT name, version FROM adopter_dogfood_items" in sql,
            when="after",
        ),
    )


def test_deterministic_sql_interleaver_for_profile_e_supersede(dogfood_tables: None) -> None:
    """Profile E interleave_supersede passes for version-fenced updates and deterministically fails unguarded writes."""
    assert_concurrent_supersede_does_not_write(_build_snapshot(fenced=True))
    with pytest.raises(AssertionError):
        assert_concurrent_supersede_does_not_write(_build_snapshot(fenced=False))
