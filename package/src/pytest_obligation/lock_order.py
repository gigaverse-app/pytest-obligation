"""
Framework-free lock-order model, cycle detection, and cross-worker capture.

Backend recorders (such as :mod:`pytest_obligation.integrations.django.lock_order`)
produce :class:`LockSequence` instances and check them with
:func:`assert_consistent_lock_order`. Sequences accepted into a process ledger
are also recorded into the active pytest capture sink (:func:`capture_lock_sequences`)
so ``pytest-xdist`` workers ship their edges to the controller, which checks the
merged lock-order graph once at session end.
"""

import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise
from typing import Any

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
    """Record accepted lock sequences into the active pytest phase sink, if any."""
    sink = _sink.get()
    if sink is None:
        return
    sink.extend(sequences)


def dump_lock_sequences(sequences: Iterable[LockSequence]) -> str:
    """Serialize lock sequences to JSON for transport across xdist worker reports."""
    payload: list[dict[str, Any]] = [
        {
            "label": seq.label,
            "tables": list(seq.tables),
            "without_waiting": sorted(seq.without_waiting),
            "unordered_groups": [sorted(group) for group in seq.unordered_groups],
        }
        for seq in sequences
    ]
    return json.dumps(payload)


def load_lock_sequences(payload: str) -> list[LockSequence]:
    """Deserialize lock sequences from JSON transported across xdist worker reports."""
    raw = json.loads(payload)
    return [
        LockSequence(
            label=item["label"],
            tables=tuple(item["tables"]),
            without_waiting=frozenset(item.get("without_waiting", ())),
            unordered_groups=tuple(frozenset(group) for group in item.get("unordered_groups", ())),
        )
        for item in raw
    ]
