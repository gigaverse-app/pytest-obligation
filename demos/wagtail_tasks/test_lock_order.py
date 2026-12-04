"""Cross-worker PostgreSQL pg_locks lock-order checks on Wagtail + django-tasks-db."""

import pytest

from pytest_obligation.integrations.django.lock_order import LockOrderRecorder
from pytest_obligation.integrations.django_tasks import db_worker_once

from .test_wagtail_tasks import a_live_page, an_image, delete_the_image, publish_new_hours


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_wagtail_publishing_lock_order_with_pg_locks(lock_order_pg_locks: LockOrderRecorder) -> None:
    """Record pg_locks relation locks while publishing a page revision in Wagtail."""
    handle = a_live_page()
    publish_new_hours(handle)
    assert lock_order_pg_locks.sequences, (
        "expected pg_locks to capture multi-table relation locks during page publishing"
    )


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_wagtail_media_delete_lock_order_with_pg_locks(lock_order_pg_locks: LockOrderRecorder) -> None:
    """Record pg_locks relation locks across Wagtail image deletion and db_worker execution on another xdist worker."""
    handle = an_image()
    delete_the_image(handle)
    db_worker_once()()
    assert lock_order_pg_locks.sequences, (
        "expected pg_locks to capture multi-table relation locks during Wagtail image deletion"
    )
