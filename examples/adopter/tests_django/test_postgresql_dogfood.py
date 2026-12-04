"""PostgreSQL adopter proofs dogfooding crash-during-recovery, pg_locks lock order, and SQL interleaving."""

from functools import partial
from uuid import uuid4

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


def test_crash_during_recovery_converges_when_reclaim_is_idempotent(dogfood_tables: None) -> None:
    delivered: set[int] = set()
    delivery = CallableDelivery(
        name="reclaiming outbox worker",
        recover=partial(pg_outbox.run_outbox_recovery, delivered, reclaim_claiming=True),
    )

    def observe_item(tag: str) -> tuple[str, int]:
        row = pg_outbox.fetch_item_by_name(tag)
        if row is None:
            return ("missing", 0)
        return (row[1], 1 if row[0] in delivered else 0)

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
        row = pg_outbox.fetch_item_by_name(tag)
        return "missing" if row is None else row[1]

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
    """First cross-worker lock-order test: UPDATE items fires AFTER UPDATE trigger locking audit."""
    item_id = pg_outbox.insert_item("lock-path-1")
    pg_outbox.set_item_status(item_id, "claiming")
    assert lock_order_pg_locks.sequences, "expected pg_locks to capture items -> trigger-locked audit sequence"


def test_pg_locks_settlement_path_order(dogfood_tables: None, lock_order_pg_locks: LockOrderRecorder) -> None:
    """Second cross-worker lock-order test: same items -> trigger-locked audit order across xdist workers."""
    item_id = pg_outbox.insert_item("lock-path-2", status="claiming")
    pg_outbox.set_item_status(item_id, "done")
    assert lock_order_pg_locks.sequences, "expected pg_locks to capture items -> trigger-locked audit sequence"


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

    with pytest.raises(AssertionError, match=r"adopter_dogfood_items.*adopter_dogfood_audit"):
        assert_consistent_lock_order(recorder.sequences)


def _claim_ownership(*, use_row_lock: bool) -> FencedOwnership:
    return FencedOwnership(
        name="adopter_dogfood_items claim",
        make_claimable=lambda: pg_outbox.insert_item(f"claim-{uuid4().hex[:8]}"),
        claim=partial(pg_outbox.claim_item, use_row_lock=use_row_lock),
        fenced_write=pg_outbox.complete_item,
        renew_lease=pg_outbox.renew_item_lease,
        expire_lease=pg_outbox.expire_item_lease,
        reclaim_stalled=pg_outbox.reclaim_stalled_item,
        observe=partial(pg_outbox.fetch_item_field, column="status"),
        claim_interleaver=django_sql_interleaver(
            match=lambda sql: "SELECT id FROM adopter_dogfood_items" in sql,
            when="after",
        ),
    )


def test_deterministic_sql_interleaver_for_profile_b_claim(dogfood_tables: None) -> None:
    """Profile B claim_interleaver passes for FOR UPDATE SKIP LOCKED and deterministically fails check-then-act."""
    assert_claim_is_exclusive_across_connections(_claim_ownership(use_row_lock=True))
    with pytest.raises(AssertionError, match=r"2 of 2 concurrent claims won.*not atomic"):
        assert_claim_is_exclusive_across_connections(_claim_ownership(use_row_lock=False))


def _snapshot(*, fenced: bool) -> SupersededSnapshot:
    item_id = pg_outbox.insert_item("initial")
    return SupersededSnapshot(
        name="adopter_dogfood_items concurrent supersede",
        take_snapshot=lambda: item_id,
        supersede=partial(pg_outbox.supersede_item_name, item_id, "editor-choice"),
        run_with_snapshot=partial(pg_outbox.write_item_from_snapshot, new_name="worker-stale", fenced=fenced),
        observe=partial(pg_outbox.fetch_item_field, item_id, "name"),
        interleave_supersede=django_sql_interleaver(
            match=lambda sql: "SELECT name, version FROM adopter_dogfood_items" in sql,
            when="after",
        ),
    )


def test_deterministic_sql_interleaver_for_profile_e_supersede(dogfood_tables: None) -> None:
    """Profile E interleave_supersede passes for version-fenced updates and deterministically fails unguarded writes."""
    assert_concurrent_supersede_does_not_write(_snapshot(fenced=True))
    with pytest.raises(AssertionError, match=r"overwrote.*editor-choice.*worker-stale"):
        assert_concurrent_supersede_does_not_write(_snapshot(fenced=False))
