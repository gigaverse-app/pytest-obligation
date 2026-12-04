"""Minimal PostgreSQL outbox operations for the Django adopter dogfood suite."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from django.db import connection, transaction

SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS adopter_dogfood_items (
        id BIGSERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'pending',
        owner_token UUID,
        lease_until TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS adopter_dogfood_audit (
        id BIGSERIAL PRIMARY KEY,
        item_id BIGINT NOT NULL REFERENCES adopter_dogfood_items(id) ON DELETE CASCADE,
        event TEXT NOT NULL
    )
    """,
    """
    CREATE OR REPLACE FUNCTION adopter_dogfood_record_status_change() RETURNS TRIGGER AS $$
    BEGIN
        IF NEW.status IS DISTINCT FROM OLD.status THEN
            INSERT INTO adopter_dogfood_audit (item_id, event) VALUES (NEW.id, NEW.status);
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS adopter_dogfood_items_audit_trg ON adopter_dogfood_items",
    """
    CREATE TRIGGER adopter_dogfood_items_audit_trg
    AFTER UPDATE OF status ON adopter_dogfood_items
    FOR EACH ROW EXECUTE FUNCTION adopter_dogfood_record_status_change()
    """,
)


def insert_item(name: str, *, status: str = "pending") -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO adopter_dogfood_items (name, status) VALUES (%s, %s) RETURNING id",
            [name, status],
        )
        row = cursor.fetchone()
        assert row is not None
        return int(row[0])


def admit_item(name: str) -> int:
    with transaction.atomic():
        return insert_item(name)


def fetch_item_by_name(name: str) -> tuple[int, str] | None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT id, status FROM adopter_dogfood_items WHERE name = %s", [name])
        row = cursor.fetchone()
        return None if row is None else (int(row[0]), str(row[1]))


def fetch_item_field(item_id: int, column: str) -> str:
    assert column in {"name", "status"}
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {column} FROM adopter_dogfood_items WHERE id = %s", [item_id])
        row = cursor.fetchone()
        assert row is not None
        return str(row[0])


def set_item_status(item_id: int, status: str) -> None:
    """Update status inside a transaction; the AFTER UPDATE trigger writes adopter_dogfood_audit."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("UPDATE adopter_dogfood_items SET status = %s WHERE id = %s", [status, item_id])


def run_outbox_recovery(delivered: set[int], *, reclaim_claiming: bool) -> None:
    """Multi-commit recovery worker: claim -> idempotent remote effect -> settle."""
    claimable = ("pending", "claiming") if reclaim_claiming else ("pending",)
    while True:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM adopter_dogfood_items WHERE status = ANY(%s) ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1",
                [list(claimable)],
            )
            row = cursor.fetchone()
            if row is None:
                return
            item_id = int(row[0])
            cursor.execute("UPDATE adopter_dogfood_items SET status = 'claiming' WHERE id = %s", [item_id])

        # Idempotent external effect outside the DB transaction.
        delivered.add(item_id)

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("UPDATE adopter_dogfood_items SET status = 'done' WHERE id = %s", [item_id])


def claim_item(*, use_row_lock: bool) -> tuple[int, UUID] | None:
    token = uuid4()
    lease_until = datetime.now(UTC) + timedelta(minutes=5)
    lock_clause = "FOR UPDATE SKIP LOCKED " if use_row_lock else ""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id FROM adopter_dogfood_items WHERE status = 'pending' ORDER BY id {lock_clause}LIMIT 1"
        )
        row = cursor.fetchone()
        if row is None:
            return None
        item_id = int(row[0])
        cursor.execute(
            "UPDATE adopter_dogfood_items SET status = 'claiming', owner_token = %s, lease_until = %s WHERE id = %s",
            [token, lease_until, item_id],
        )
        return item_id, token


def complete_item(item_id: int, token: UUID) -> bool:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE adopter_dogfood_items SET status = 'done' WHERE id = %s AND owner_token = %s",
            [item_id, token],
        )
        return cursor.rowcount == 1


def renew_item_lease(item_id: int, token: UUID) -> bool:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE adopter_dogfood_items SET lease_until = %s WHERE id = %s AND owner_token = %s",
            [datetime.now(UTC) + timedelta(minutes=5), item_id, token],
        )
        return cursor.rowcount == 1


def expire_item_lease(item_id: int) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE adopter_dogfood_items SET lease_until = %s WHERE id = %s",
            [datetime.now(UTC) - timedelta(minutes=5), item_id],
        )


def reclaim_stalled_item(item_id: int) -> str | None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE adopter_dogfood_items SET status = 'pending', owner_token = NULL "
            "WHERE id = %s AND status = 'claiming' AND lease_until < %s",
            [item_id, datetime.now(UTC)],
        )
        return "reclaimed" if cursor.rowcount == 1 else None


def supersede_item_name(item_id: int, new_name: str) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE adopter_dogfood_items SET name = %s, version = version + 1 WHERE id = %s",
            [new_name, item_id],
        )


def write_item_from_snapshot(item_id: int, new_name: str, *, fenced: bool) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT name, version FROM adopter_dogfood_items WHERE id = %s", [item_id])
        row = cursor.fetchone()
        assert row is not None
        seen_version = int(row[1])
        if fenced:
            cursor.execute(
                "UPDATE adopter_dogfood_items SET name = %s, version = version + 1 WHERE id = %s AND version = %s",
                [new_name, item_id, seen_version],
            )
        else:
            cursor.execute("UPDATE adopter_dogfood_items SET name = %s WHERE id = %s", [new_name, item_id])
