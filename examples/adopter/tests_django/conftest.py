"""Register Django PostgreSQL fixtures when the Django extra is installed."""

import importlib.util

if importlib.util.find_spec("django") is not None:
    from pytest_obligation.integrations.django.lock_order import lock_order_pg_locks  # noqa: F401
