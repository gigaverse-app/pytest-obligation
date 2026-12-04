"""
Framework-free lock-order model, cycle detection, and cross-worker capture.

Backend recorders (such as :mod:`pytest_obligation.integrations.django.lock_order`)
produce :class:`LockSequence` instances and check them with
:func:`assert_consistent_lock_order`. Sequences accepted into a process ledger
are also queued for the next pytest phase report, including recordings from
threads started by the test. The xdist controller checks the merged graph at
session end. Explicit captures can inspect sequences in their own context.
"""

import json
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise

from pytest_obligation.models import HarnessModel


class LockSequence(HarnessModel):
    """Distinct tables in first-lock order within one outermost transaction."""

    label: str
    tables: tuple[str, ...]
    #: Tables every lock of which, in this transaction, was taken without waiting (``SKIP LOCKED``,
    #: ``NOWAIT``): the transaction never waits for them, so no edge leads into them.
    without_waiting: frozenset[str] = frozenset()
    #: Members first seen in one statement have no observed acquisition order within that group.
    unordered_groups: tuple[frozenset[str], ...] = ()


def assert_consistent_lock_order(sequences: Iterable[LockSequence]) -> None:
    """Every pair of tables must be locked in one global order across all recorded transactions."""
    witness: dict[tuple[str, str], LockSequence] = {}
    # A table's predecessors: every table some transaction locked before it.
    graph = TopologicalSorter[str]()
    for sequence in sequences:
        for index, first in enumerate(sequence.tables):
            for second in sequence.tables[index + 1 :]:
                if second in sequence.without_waiting:
                    continue  # never waited for, so this transaction cannot be stuck waiting on it
                if any(first in group and second in group for group in sequence.unordered_groups):
                    continue
                witness.setdefault((first, second), sequence)
                graph.add(second, first)
    try:
        graph.prepare()
    except CycleError as error:
        # Each node of the reported cycle precedes the next; the first is repeated at the end.
        cycle: list[str] = error.args[1]
        lines = [f"  {first} -> {second}  (in {witness[(first, second)].label})" for first, second in pairwise(cycle)]
        raise AssertionError(
            "inconsistent row-lock order; these transactions can deadlock each other:\n" + "\n".join(lines)
        ) from None


_sink: ContextVar[list[LockSequence] | None] = ContextVar("obligation_lock_order", default=None)


# Pytest runs one item per worker process. Recorder threads in that worker
# publish completed batches to the same queue, even without a copied Context.
_ReportQueue = deque[tuple[LockSequence, ...]]
_reports: _ReportQueue | None = None


@contextmanager
def capture_lock_reports() -> Iterator[_ReportQueue]:
    """Queue accepted recordings from all threads until pytest's test loop finishes."""
    global _reports
    previous = _reports
    queue: _ReportQueue = deque()
    _reports = queue
    try:
        yield queue
    finally:
        _reports = previous


@contextmanager
def capture_lock_sequences() -> Iterator[list[LockSequence]]:
    """Capture accepted lock sequences emitted during a test phase for cross-worker merging."""
    captured: list[LockSequence] = []
    token = _sink.set(captured)
    try:
        yield captured
    finally:
        _sink.reset(token)


def record_lock_sequences(sequences: Iterable[LockSequence]) -> None:
    """Publish accepted sequences to the active pytest session and local capture."""
    queue = _reports
    if queue is not None:
        sequences = tuple(sequences)
        queue.append(sequences)
    sink = _sink.get()
    if sink is not None:
        sink.extend(sequences)


def dump_lock_sequences(sequences: Iterable[LockSequence]) -> str:
    """Serialize lock sequences to JSON for transport across xdist worker reports."""
    return json.dumps([seq.model_dump(mode="json") for seq in sequences])


def load_lock_sequences(payload: str) -> list[LockSequence]:
    """Deserialize lock sequences from JSON transported across xdist worker reports."""
    return [LockSequence.model_validate(item) for item in json.loads(payload)]
