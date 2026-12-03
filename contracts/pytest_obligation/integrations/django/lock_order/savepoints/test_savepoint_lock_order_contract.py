# gv:test-dependency: package/tests/django/settings.py
"""Replay the two-table savepoint histories against the Django lock-order recorder."""

import pytest
from pytest_quint_connect import quint_contract

# pytest-django selects database aliases at collection, before Quint resolves its driver fixture.
pytestmark = pytest.mark.django_db(transaction=True)

test_savepoint_lock_order = quint_contract("quint-connect.json", driver="savepoint_lock_order_driver")
