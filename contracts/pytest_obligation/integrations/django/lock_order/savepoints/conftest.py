"""Map each trace prefix to a real PostgreSQL transaction and read its completed lock report."""

import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from pytest_quint_connect import HistoryContext
from savepoint_lock_order_driver import SavepointLockOrderDriver, View

from pytest_obligation.integrations.django import lock_order

TABLE = {"a": '"a"', "b": '"b"'}
MARK = {"s": '"s"', "t": '"t"'}


class ForgetObservedOrder(lock_order.LockOrderRecorder):
    """Keep the live-lock rollback, but erase the ordering evidence it emitted."""

    def _savepoint(self, command: str, identifier: str) -> None:
        before = len(self.sequences)
        super()._savepoint(command, identifier)
        if command == "ROLLBACK":
            del self.sequences[before:]


def shipped_recorder():
    source = Path(__file__).with_name("history") / "recorder-1e88901.py.txt"
    data = source.read_bytes()
    assert hashlib.sha256(data).hexdigest() == "03cc27a4c9d767300a731bc026ef56d7b5293739578cd1bd84087deb6f4aeaf4"
    namespace = vars(lock_order).copy()
    exec(compile(data, str(source), "exec"), namespace)
    return namespace["LockOrderRecorder"]


class RecorderDriver(SavepointLockOrderDriver):
    def __init__(self, recorder: type[lock_order.LockOrderRecorder]) -> None:
        self.recorder = recorder
        self.commands: list[str] = []

    def init(self) -> None:
        self.commands.clear()

    def lock_row(self, arg: str) -> None:
        self.commands.append(f"SELECT id FROM {TABLE[arg]} FOR UPDATE")

    def save(self, arg: str) -> None:
        self.commands.append(f"SAVEPOINT {MARK[arg]}")

    def rollback_to(self, arg: str) -> None:
        self.commands.append(f"ROLLBACK TO SAVEPOINT {MARK[arg]}")

    def release(self, arg: str) -> None:
        self.commands.append(f"RELEASE SAVEPOINT {MARK[arg]}")

    def inspect(self) -> None:
        pass

    def observe(self) -> View:
        # The public report is complete at transaction end. Replay this short prefix
        # in a fresh transaction so every model step can use that same public boundary.
        with (
            patch.object(lock_order, "LockOrderRecorder", self.recorder),
            lock_order.record_lock_order("trace") as report,
        ):
            with transaction.atomic(), connection.cursor() as cursor:
                for command in self.commands:
                    cursor.execute(command)
        orders = {seq.tables for seq in report.sequences}
        return {"aBeforeB": ("a", "b") in orders, "bBeforeA": ("b", "a") in orders}


@pytest.fixture
def savepoint_lock_order_driver(transactional_db):
    with connection.cursor() as cursor, transaction.atomic():
        for table in TABLE.values():
            cursor.execute(f"CREATE TEMP TABLE {table} (id integer PRIMARY KEY)")
            cursor.execute(f"INSERT INTO {table} VALUES (1)")

    def start(context: HistoryContext) -> RecorderDriver:
        if context.mutant == "shipped-1e88901":
            return RecorderDriver(shipped_recorder())
        if context.mutant == "forget-observed-order":
            return RecorderDriver(ForgetObservedOrder)
        assert context.mutant is None
        return RecorderDriver(lock_order.LockOrderRecorder)

    try:
        yield start
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE pg_temp."a", pg_temp."b"')
