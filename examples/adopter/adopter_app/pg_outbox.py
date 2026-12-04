"""Minimal PostgreSQL outbox operations for the Django adopter dogfood suite."""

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
