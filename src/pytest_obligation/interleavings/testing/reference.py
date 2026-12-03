"""Root-owned reference for testing the runner; never an application conformance claim."""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from itertools import combinations
from typing import Literal

from pytest_obligation.interleavings.engine.provider import AcceptedProviderRequest

from ..bindings import EvidenceArrival, EvidenceExpectation, EvidenceSession, InFlightSession, Intent
from ..engine.provider import ProviderControl


@contextmanager
def reference(
    *,
    forget: bool = False,
    inline_retirement: bool = False,
    recreation: bool = False,
    lose_rollback: bool = False,
    forget_at: int = 0,
    quiet_corruption: Literal["acknowledgement", "desired-revision"] | None = None,
    repair_recoveries: int = 0,
    replay_safe: bool = True,
    receipt_only: bool = False,
    trust_receipts_from_revision: int = 0,
    confirm_receipt_during_recovery: bool = False,
) -> Iterator[InFlightSession[int, str, str]]:
    """
    Conforming writer unless a counterfeit flag is set.

    By default the writer confirms from the provider's reply, which is correct for
    an API that guarantees completion. receipt_only confirms only from the
    provider's applied revision, as an acknowledgement-only seam requires.
    forget skips handles believed finished during recovery. replay_safe=False
    sends each revision at most once.
    Receipt counterfeits either trust update replies from a chosen revision or
    defer premature confirmation to a recovery turn before a later repair.
    """
    desired: dict[int, str] = {}
    remote: dict[int, str] = {}
    applied: dict[int, int] = {}
    revisions: dict[int, int] = {}
    ack: dict[int, int] = {}
    finished: set[int] = set()
    sent: set[str] = set()
    receipts: set[int] = set()
    provider = ProviderControl(accept=lambda apply: AcceptedProviderRequest(apply=apply))

    def apply(handle: int, value: str, revision: int) -> None:
        remote[handle] = value
        applied[handle] = revision

    def reconcile(handle: int) -> None:
        # Provider state, not the reply, is the evidence of an applied revision.
        if applied.get(handle) == revisions[handle]:
            ack[handle] = revisions[handle]

    def write(handle: int, *, propagate: bool = False) -> None:
        value, revision = desired[handle], revisions[handle]
        identity = str(handle) if replay_safe else f"{handle}@{revision}"
        if not replay_safe and identity in sent:
            return  # An accepted or uncertain occurrence is never sent again.
        sent.add(identity)
        try:
            provider.invoke("write", identity, partial(apply, handle, value, revision))
        except TimeoutError:
            if propagate:
                raise
            return
        finished.add(handle)
        if receipt_only and not (trust_receipts_from_revision and revision >= trust_receipts_from_revision):
            reconcile(handle)
            if confirm_receipt_during_recovery and applied.get(handle) != revision:
                receipts.add(handle)
        else:
            ack[handle] = revision  # The reply confirms completion.

    def admit(value: str) -> int:
        handle = len(desired)
        desired[handle] = value
        revisions[handle] = 1
        return handle

    def change(handle: int, value: str) -> None:
        desired[handle] = value
        revisions[handle] += 1
        write(handle)

    def retire(handle: int) -> None:
        previous, revision = desired[handle], revisions[handle]
        desired[handle] = "B"
        revisions[handle] += 1
        try:
            write(handle, propagate=True)
        except TimeoutError:
            # A synchronous command rejects instead of admitting retirement.
            if not lose_rollback:
                desired[handle], revisions[handle] = previous, revision
            write(handle)
            raise

    def recreate(handle: int, value: str) -> int:
        change(handle, value)
        return handle

    repairs_left = repair_recoveries

    def recover() -> None:
        nonlocal repairs_left
        if repairs_left:
            # Bounded defensive repair: rewrite settled values for the first few recoveries.
            repairs_left -= 1
            for handle in finished:
                write(handle)
        for handle in desired:
            if handle in receipts:
                ack[handle] = revisions[handle]  # Counterfeit receipt consumer.
                receipts.remove(handle)
                continue
            if (forget or (forget_at and revisions[handle] >= forget_at)) and handle in finished:
                continue
            if not replay_safe:
                reconcile(handle)
                if ack.get(handle) != revisions[handle]:
                    write(handle)
            elif remote.get(handle) != desired[handle] or ack.get(handle) != revisions[handle]:
                write(handle)
        if quiet_corruption:
            for handle in finished:
                ack[handle] = revisions[handle] + 1
                if quiet_corruption == "desired-revision":
                    revisions[handle] = ack[handle]

    yield InFlightSession(
        intents={value: Intent(value=value, expected=value) for value in ("A", "B", "C")},
        admit=admit,
        start=write,
        change=change,
        retire=retire if inline_retirement else None,
        retired="B" if inline_retirement else None,
        recreate=recreate if recreation else None,
        authority=lambda h: (desired[h], revisions[h]),
        rejection_errors=(TimeoutError,),
        observe=lambda h: remote.get(h, ""),
        recover=recover,
        advance=lambda seconds: None,
        retained=lambda h: True,
        provider=provider,
        desired_identity=lambda h: str(revisions[h]),
        acknowledged_identity=lambda h: str(ack.get(h)),
    )


@contextmanager
def evidence_reference(*, forget: bool = False) -> Iterator[EvidenceSession[frozenset[str]]]:
    visible: set[str] = set()
    applied: set[str] = set()
    closed = False

    def consume() -> None:
        nonlocal closed
        if not closed:
            applied.update(visible)
        if forget and visible:
            closed = True

    names = ("x", "y", "z")
    expected = {frozenset(group): frozenset(group) for size in range(4) for group in combinations(names, size)}
    yield EvidenceSession(
        prepare=lambda: None,
        facts={name: EvidenceArrival(publish=partial(visible.add, name), consume=consume) for name in names},
        observe=lambda: frozenset(applied),
        expectations={
            group: EvidenceExpectation(observation=observation, effects={}) for group, observation in expected.items()
        },
        recover=consume,
        advance=lambda seconds: None,
        effects=lambda: {},
        actor_scope=nullcontext,
    )


@contextmanager
def retained_unknown_reference(
    *, evidence_key=("write", "0"), corrupt=False, new_key=False, evidence_disappears=False, claim_all=False
):
    with reference(repair_recoveries=100_000, quiet_corruption="acknowledgement" if corrupt else None) as session:
        original = session.recover
        ticks = 0
        evidence_reads = 0

        def recover():
            nonlocal ticks
            original()
            ticks += 1
            if new_key:
                session.provider.invoke("write", f"unowned-{ticks}", lambda: None)

        def evidence(key):
            nonlocal evidence_reads
            evidence_reads += 1
            return (claim_all or key == evidence_key) and not (evidence_disappears and evidence_reads > 1)

        yield session.model_copy(update={"recover": recover, "uncertain_repair_owed": evidence})


@contextmanager
def notification_publisher(*, drop_updates: bool = False) -> Iterator[InFlightSession[int, str, bool]]:
    # The publisher owns desired and acknowledged revisions. Only the provider
    # callback appends to the channel, so a held message can arrive out of order.
    desired: dict[int, int] = {}
    acknowledged: dict[int, int] = {}
    messages: list[tuple[int, int]] = []
    provider = ProviderControl(accept=lambda apply: AcceptedProviderRequest(apply=apply))

    def admit(value: str) -> int:
        handle = len(desired)
        desired[handle] = 1
        return handle

    def publish(handle: int) -> None:
        revision = desired[handle]
        with provider.explained_failures(TimeoutError):
            if not (drop_updates and revision > 1):
                provider.invoke("write", str(handle), partial(messages.append, (handle, revision)))
            acknowledged[handle] = revision

    def change(handle: int, value: str) -> None:
        desired[handle] += 1
        publish(handle)

    def recover() -> None:
        for handle, revision in desired.items():
            if acknowledged.get(handle) != revision:
                publish(handle)

    yield InFlightSession(
        intents={value: Intent(value=value, expected=True) for value in ("A", "B", "C")},
        admit=admit,
        start=publish,
        change=change,
        observe=lambda handle: (handle, desired[handle]) in messages,
        recover=recover,
        advance=lambda seconds: None,
        retained=lambda handle: handle in desired,
        provider=provider,
        desired_identity=lambda handle: str(desired[handle]),
        acknowledged_identity=lambda handle: str(acknowledged.get(handle)),
    )
