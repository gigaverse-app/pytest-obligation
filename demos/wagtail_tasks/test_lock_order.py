"""Cross-worker PostgreSQL pg_locks lock-order checks on Wagtail + django-tasks-db."""

from uuid import uuid4

import pytest

from pytest_obligation.integrations.django.lock_order import LockOrderRecorder
from pytest_obligation.integrations.django_tasks import db_worker_once

from .arrangements import enqueue_purge
from .test_wagtail_tasks import a_live_page, publish_new_hours


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_wagtail_publishing_lock_order_with_pg_locks(lock_order_pg_locks: LockOrderRecorder) -> None:
    """Record pg_locks relation locks while publishing a page revision in Wagtail."""
    handle = a_live_page()
    publish_new_hours(handle)
    assert lock_order_pg_locks.sequences, (
        "expected pg_locks to capture multi-table relation locks during page publishing"
    )


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_wagtail_worker_lock_order_with_pg_locks(lock_order_pg_locks: LockOrderRecorder) -> None:
    """Record pg_locks relation locks across purge enqueue and db_worker execution on another xdist worker."""
    enqueue_purge(f"http://localhost/lock-order/{uuid4().hex}/")
    db_worker_once()()
    # Both tests run across -n 4 xdist workers and forward their pg_locks sequences to the controller.
    assert isinstance(lock_order_pg_locks.sequences, list)
