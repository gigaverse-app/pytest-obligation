# gv:test-dependency: package/tests/django/settings.py
"""Replay the two-table savepoint histories against the Django lock-order recorder."""

from pytest_quint_connect import quint_contract

test_savepoint_lock_order = quint_contract("quint-connect.json", driver="savepoint_lock_order_driver")
