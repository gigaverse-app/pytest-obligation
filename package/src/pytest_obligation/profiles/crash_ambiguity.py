"""
Profile C of the due-work harness: crash ambiguity (ambiguity-aware execution).

Discovery finds outstanding work; ownership decides who runs it. This profile
covers the part that no queue library or datastore provides: **what happens when
the provider's answer never arrives.**

The pivot is a single distinction. When an owner dies mid-effect, the recovery
path must be able to tell apart:

* a claim that died **before** calling the provider — nothing happened, so
  retrying is safe; and
* a claim that died **after** calling it — something may have happened, so
  retrying could duplicate a real-world effect.

Nothing in the row's state can distinguish those two *after the fact*. The only
way is to have committed a record of the attempt **before** the call. That is why
attempt-before-provider ordering is an invariant here rather than an
implementation detail, and it is the whole reason this profile exists.

One adapter invariant and six behavioral invariants:

0. **Ordinary due work is production-bound** — the adapter invokes the
   runtime's retry selection instead of reconstructing it in test code.

1. **Attempt recorded before the call** — an in-flight attempt is durably
   discoverable while the provider call is outstanding.
2. **A dead claim with an open attempt becomes ambiguous** — never a retry.
3. **A dead claim with no attempt is retryable** — the complement of 2. Together
   they are the distinction above; either one alone is satisfiable by a
   degenerate implementation that always picks the same branch.
4. **Ambiguity is not resolved by blind retry** — an ambiguous row is not
   re-dispatched as if it were ordinary due work.
5. **Late evidence resolves ambiguity** — an ambiguous row can reach a terminal
   state when the provider's outcome is learned afterwards, otherwise ambiguity
   is a permanent leak.
6. **Terminal is monotonic** — once terminal, later evidence cannot move it, so
   a slow reconciler cannot resurrect settled work.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, Never
from uuid import UUID

from pytest_obligation.binding import (
    INVOCATION_AUTHORING_OPERATIONS,
    SELECTION_AUTHORING_OPERATIONS,
    assert_test_binding_delegates_to_production,
    assert_test_binding_forwards,
)
from pytest_obligation.models import HarnessModel, ObligationContractDesignError


class AmbiguityFault(HarnessModel):
    """Drive the production transition with a counted fault and independently observe provider calls."""

    run: Callable[[Any, UUID], object]
    #: Install a dependency fault that calls fail(error) at the point it would raise.
    inject: Callable[[Callable[[Exception], Never]], AbstractContextManager[Any]]
    provider_calls: Callable[[], int]

    def exercise(self, row_id: Any, token: UUID, *, expected_calls: int) -> None:
        before = self.provider_calls()
        at_fault: list[int] = []
        injected: Exception | None = None

        def fail(error: Exception) -> Never:
            nonlocal injected
            at_fault.append(self.provider_calls() - before)
            injected = error
            raise error

        with self.inject(fail):
            try:
                self.run(row_id, token)
            except Exception as error:
                if error is not injected and (injected is None or error.__cause__ is not injected):
                    raise
        assert len(at_fault) == 1, "declared ambiguity fault must fire exactly once"
        assert at_fault == [expected_calls], (
            f"expected {expected_calls} provider calls at the fault, observed {at_fault}"
        )
        calls = self.provider_calls() - before
        assert calls == expected_calls, f"expected {expected_calls} provider calls across the fault, observed {calls}"


class AmbiguityAware(HarnessModel):
    """One domain's ambiguity handling, described so the proofs can drive it."""

    name: str

    #: Create one claimable row and claim it. Returns ``(row_id, token)``.
    claim: Callable[[], tuple[Any, UUID]]

    #: Record an attempt for a claimed row. Must be callable — and committed —
    #: BEFORE the provider call.
    start_attempt: Callable[[Any, UUID], Any]

    #: The row's open (unfinalized) attempt, or None.
    open_attempt: Callable[[Any], Any | None]

    #: Force the lease into the past, simulating an owner that died.
    expire_lease: Callable[[Any], None]

    #: The recovery path's disposition for a dead claim.
    resolve_stalled: Callable[[Any], Any]

    #: The disposition value meaning "outcome unknown".
    ambiguous_disposition: Any

    #: The disposition value meaning "safe to run again".
    retryable_disposition: Any

    #: The row's current state, as a plain string.
    state_of: Callable[[Any], str]

    #: The state name meaning "outcome unknown".
    ambiguous_state: str

    #: States from which no further transition is legal.
    terminal_states: tuple[str, ...]

    #: Apply late provider evidence to an ambiguous row. Returns the new state.
    apply_late_evidence: Callable[[Any], str]

    #: The due-work selection used for ordinary re-dispatch, as a collection of
    #: row identifiers. Invariant 4 asserts an ambiguous row is absent from it.
    due_work_ids: Callable[[], Any]

    #: Optional: exercise a clean pre-call refusal (0 provider calls) for a
    #: claimed row. Proves no open attempt is left behind and the row stays
    #: retryable rather than landing in ambiguity.
    refuse_before_provider_call: AmbiguityFault | None = None
    #: Advance the test clock to this row's retry deadline, if one is scheduled.
    advance_to_retry: Callable[[Any], None] | None = None

    #: Optional: exercise a post-call validation or classification hook raising
    #: once after an attempt has started. Proves the work is not blindly
    #: retried and remains/lands in ambiguity.
    fail_classification_once: AmbiguityFault | None = None


def assert_ambiguity_transitions_are_production_bound(ambiguity: AmbiguityAware) -> None:
    """
    INVARIANT 0a: ambiguity callbacks invoke production transitions.

    ``claim`` is deliberately absent from this authorship loop: its contract
    explicitly includes *arranging* the claimable row ("create one claimable
    row and claim it"), and arrange code legitimately reaches factories that
    ``create`` — checking it here would accuse the field's documented job.
    The claiming itself still cannot float free of production: the delegation
    half (:func:`assert_ambiguity_bindings_are_production_bound`) checks it.
    """
    checks: list[tuple[str, Callable[..., Any], str]] = [
        ("start_attempt", ambiguity.start_attempt, "the production attempt-start transition"),
        ("resolve_stalled", ambiguity.resolve_stalled, "the production stalled-work resolution"),
        ("apply_late_evidence", ambiguity.apply_late_evidence, "the production evidence-application transition"),
    ]
    if ambiguity.refuse_before_provider_call is not None:
        checks.append(
            (
                "refuse_before_provider_call",
                ambiguity.refuse_before_provider_call.run,
                "the production pre-call refusal",
            )
        )
    if ambiguity.fail_classification_once is not None:
        checks.append(
            (
                "fail_classification_once",
                ambiguity.fail_classification_once.run,
                "the production post-call classification path",
            )
        )
    for field, binding, shape in checks:
        assert_test_binding_forwards(
            adopter=ambiguity.name,
            field=field,
            binding=binding,
            forbidden=INVOCATION_AUTHORING_OPERATIONS,
            production_shape=shape,
        )


def assert_ordinary_due_work_is_production_bound(ambiguity: AmbiguityAware) -> None:
    """INVARIANT 0: ordinary retry selection is runtime code, not a test copy."""
    assert_test_binding_forwards(
        adopter=ambiguity.name,
        field="due_work_ids",
        binding=ambiguity.due_work_ids,
        forbidden=SELECTION_AUTHORING_OPERATIONS,
        production_shape="the ordinary retry selection",
    )


def assert_ambiguity_bindings_are_production_bound(ambiguity: AmbiguityAware) -> None:
    """
    INVARIANT 0b, delegation half: the profile's transitions REACH runtime code.

    The authorship halves
    (:func:`assert_ambiguity_transitions_are_production_bound`,
    :func:`assert_ordinary_due_work_is_production_bound`) run with the
    behavioral tuple and reject ORM re-implementations. What they cannot reject
    is a test-side state machine over a dict, which passes every behavioral
    proof of this profile — attempt-before-provider, ambiguous-versus-
    retryable, terminal monotonicity — while the production reaper it stands in
    for does none of it. This delegation check runs at the contract layer and
    in the composite, where the raw tuple's mutation catalogs are not in play.
    ``claim`` is included: its contract covers arranging the claimable row,
    but the claiming itself — the path that issues the token every other
    transition is fenced by — must still be production's. ``open_attempt`` and
    ``state_of`` are observers and stay unchecked.
    """
    fields = {
        name: getattr(ambiguity, name) for name in ("claim", "start_attempt", "resolve_stalled", "apply_late_evidence")
    }
    for name in ("refuse_before_provider_call", "fail_classification_once"):
        fault = getattr(ambiguity, name)
        if fault is not None:
            fields[name] = fault.run
    for field_name, binding in fields.items():
        assert_test_binding_delegates_to_production(
            adopter=ambiguity.name,
            field=field_name,
            binding=binding,
            production_shape=f"the production {field_name.replace('_', ' ')} transition",
        )


def assert_attempt_is_recorded_before_the_provider_call(
    ambiguity: AmbiguityAware,
) -> None:
    """INVARIANT 1: an in-flight attempt is durably discoverable."""
    row_id, token = ambiguity.claim()
    assert ambiguity.open_attempt(row_id) is None, (
        f"{ambiguity.name}: a freshly claimed row already reports an open "
        f"attempt, so this proof cannot distinguish before from after"
    )
    ambiguity.start_attempt(row_id, token)
    assert ambiguity.open_attempt(row_id) is not None, (
        f"{ambiguity.name}: no open attempt is visible after start_attempt. "
        f"If the attempt is only recorded once the provider replies, a crash "
        f"during the call is indistinguishable from a crash before it"
    )


def assert_dead_claim_with_open_attempt_is_ambiguous(
    ambiguity: AmbiguityAware,
) -> None:
    """INVARIANT 2: a maybe-applied effect is never blindly retried."""
    row_id, token = ambiguity.claim()
    ambiguity.start_attempt(row_id, token)
    ambiguity.expire_lease(row_id)

    disposition = ambiguity.resolve_stalled(row_id)
    assert disposition == ambiguity.ambiguous_disposition, (
        f"{ambiguity.name}: a dead claim holding an OPEN attempt resolved to "
        f"{disposition!r}, not {ambiguity.ambiguous_disposition!r}. The provider "
        f"may already have applied the effect, so this path would duplicate it"
    )
    assert ambiguity.state_of(row_id) == ambiguity.ambiguous_state, (
        f"{ambiguity.name}: the row did not land in {ambiguity.ambiguous_state!r} after an ambiguous disposition"
    )
    if ambiguity.fail_classification_once is not None:
        assert_post_call_validation_failure_leaves_ambiguity(ambiguity)


def assert_dead_claim_without_attempt_is_retryable(
    ambiguity: AmbiguityAware,
) -> None:
    """
    INVARIANT 3: work that provably never ran is not stranded as ambiguous.

    The complement of invariant 2. Without this, an implementation that marks
    *everything* ambiguous would pass invariant 2 while never retrying anything
    — safe but useless.
    """
    row_id, _ = ambiguity.claim()
    assert ambiguity.open_attempt(row_id) is None, f"{ambiguity.name}: expected no attempt before the provider call"
    ambiguity.expire_lease(row_id)

    disposition = ambiguity.resolve_stalled(row_id)
    assert disposition == ambiguity.retryable_disposition, (
        f"{ambiguity.name}: a dead claim that never recorded an attempt "
        f"resolved to {disposition!r}, not {ambiguity.retryable_disposition!r}. "
        f"The provider was never called, so this work is safe to retry and "
        f"treating it as ambiguous strands it behind manual reconciliation"
    )
    if ambiguity.refuse_before_provider_call is not None:
        assert_clean_refusal_before_provider_call_stays_retryable(ambiguity)


def assert_ambiguity_is_not_resolved_by_blind_retry(
    ambiguity: AmbiguityAware,
) -> None:
    """INVARIANT 4: an ambiguous row is not ordinary due work."""
    row_id, token = ambiguity.claim()
    ambiguity.start_attempt(row_id, token)
    ambiguity.expire_lease(row_id)
    ambiguity.resolve_stalled(row_id)
    assert ambiguity.state_of(row_id) == ambiguity.ambiguous_state

    assert row_id not in ambiguity.due_work_ids(), (
        f"{ambiguity.name}: an ambiguous row appears in the ordinary due-work "
        f"selection, so the scheduled sweep would re-dispatch it and duplicate "
        f"a possibly-applied effect. Ambiguity must be resolved by evidence, "
        f"not by retry"
    )


def assert_late_evidence_resolves_ambiguity(ambiguity: AmbiguityAware) -> None:
    """INVARIANT 5: ambiguity is not a permanent leak."""
    row_id, token = ambiguity.claim()
    ambiguity.start_attempt(row_id, token)
    ambiguity.expire_lease(row_id)
    ambiguity.resolve_stalled(row_id)
    assert ambiguity.state_of(row_id) == ambiguity.ambiguous_state

    resulting = ambiguity.apply_late_evidence(row_id)
    assert resulting in ambiguity.terminal_states, (
        f"{ambiguity.name}: applying late provider evidence to an ambiguous row "
        f"produced {resulting!r}, which is not terminal "
        f"({ambiguity.terminal_states!r}). Ambiguous work must have a path to a "
        f"definite outcome or it accumulates forever"
    )


def assert_terminal_is_monotonic(ambiguity: AmbiguityAware) -> None:
    """INVARIANT 6: settled work cannot be resurrected."""
    row_id, token = ambiguity.claim()
    ambiguity.start_attempt(row_id, token)
    ambiguity.expire_lease(row_id)
    ambiguity.resolve_stalled(row_id)
    settled = ambiguity.apply_late_evidence(row_id)
    assert settled in ambiguity.terminal_states

    try:
        again = ambiguity.apply_late_evidence(row_id)
    except Exception:
        return  # refusing a second application is a legitimate design
    assert again == settled, (
        f"{ambiguity.name}: re-applying evidence moved a terminal row from "
        f"{settled!r} to {again!r}. A slow or duplicated reconciler must not be "
        f"able to reopen settled work"
    )


def assert_clean_refusal_before_provider_call_stays_retryable(ambiguity: AmbiguityAware) -> None:
    """
    INVARIANT 7 (opt-in): a clean pre-call refusal (0 provider calls) leaves no open attempt and stays retryable.

    Catches paths that pre-insert an attempt before policy or precondition checks
    and forget to remove/close it on refusal, stranding work that never called
    the provider in ambiguity.
    """
    if ambiguity.refuse_before_provider_call is None:
        raise ObligationContractDesignError(
            f"{ambiguity.name}: declare refuse_before_provider_call on AmbiguityAware to run this proof"
        )
    row_id, token = ambiguity.claim()
    ambiguity.refuse_before_provider_call.exercise(row_id, token, expected_calls=0)
    assert ambiguity.open_attempt(row_id) is None, (
        f"{ambiguity.name}: a pre-call refusal left an OPEN attempt on the row even though no provider call "
        f"was made; recovery would misclassify it as ambiguous"
    )
    assert ambiguity.state_of(row_id) != ambiguity.ambiguous_state, (
        f"{ambiguity.name}: a pre-call refusal landed the row in {ambiguity.ambiguous_state!r} even though "
        f"no provider call was made"
    )

    def selected_for_retry() -> bool:
        assert ambiguity.state_of(row_id) not in ambiguity.terminal_states, (
            f"{ambiguity.name}: refused work reached a terminal state without a provider call"
        )
        if row_id in ambiguity.due_work_ids():
            return True
        if ambiguity.advance_to_retry is None:
            return False
        ambiguity.advance_to_retry(row_id)
        return row_id in ambiguity.due_work_ids()

    if not selected_for_retry():
        ambiguity.expire_lease(row_id)
        disposition = ambiguity.resolve_stalled(row_id)
        assert disposition == ambiguity.retryable_disposition, (
            f"{ambiguity.name}: after a pre-call refusal, stalled resolution returned {disposition!r}, "
            f"not {ambiguity.retryable_disposition!r}"
        )
        assert ambiguity.state_of(row_id) != ambiguity.ambiguous_state, (
            f"{ambiguity.name}: stalled resolution after a pre-call refusal moved the row into "
            f"{ambiguity.ambiguous_state!r} instead of keeping it retryable"
        )

        assert selected_for_retry(), f"{ambiguity.name}: refused work is absent from ordinary retry"


def assert_post_call_validation_failure_leaves_ambiguity(ambiguity: AmbiguityAware) -> None:
    """
    INVARIANT 8 (opt-in): a post-call validation or classification failure is never silently retried.

    Once an attempt is open (the provider may have applied the effect), a bug or
    exception in post-call validation/classification must leave the work
    excluded from ordinary retry and resolve to ambiguity rather than retrying.
    """
    if ambiguity.fail_classification_once is None:
        raise ObligationContractDesignError(
            f"{ambiguity.name}: declare fail_classification_once on AmbiguityAware to run this proof"
        )
    row_id, token = ambiguity.claim()
    ambiguity.start_attempt(row_id, token)
    assert ambiguity.open_attempt(row_id) is not None, (
        f"{ambiguity.name}: positive control failed: no open attempt visible before fail_classification_once"
    )
    ambiguity.fail_classification_once.exercise(row_id, token, expected_calls=1)
    assert row_id not in ambiguity.due_work_ids(), (
        f"{ambiguity.name}: a post-call classification failure returned the row to ordinary due work; "
        f"retrying an already-started attempt would duplicate a possibly-applied effect"
    )
    if ambiguity.state_of(row_id) != ambiguity.ambiguous_state:
        ambiguity.expire_lease(row_id)
        disposition = ambiguity.resolve_stalled(row_id)
        assert disposition == ambiguity.ambiguous_disposition, (
            f"{ambiguity.name}: after a post-call classification failure, stalled resolution returned "
            f"{disposition!r}, not {ambiguity.ambiguous_disposition!r}"
        )
        assert ambiguity.state_of(row_id) == ambiguity.ambiguous_state, (
            f"{ambiguity.name}: row did not land in {ambiguity.ambiguous_state!r} after post-call classification failure"
        )
    assert row_id not in ambiguity.due_work_ids(), (
        f"{ambiguity.name}: row became eligible for ordinary blind retry after resolving post-call failure"
    )


AMBIGUITY_PROOFS: tuple[Callable[[AmbiguityAware], None], ...] = (
    assert_ambiguity_transitions_are_production_bound,
    assert_ordinary_due_work_is_production_bound,
    assert_attempt_is_recorded_before_the_provider_call,
    assert_dead_claim_with_open_attempt_is_ambiguous,
    assert_dead_claim_without_attempt_is_retryable,
    assert_ambiguity_is_not_resolved_by_blind_retry,
    assert_late_evidence_resolves_ambiguity,
    assert_terminal_is_monotonic,
)


def assert_ambiguity_contract(ambiguity: AmbiguityAware) -> None:
    assert_ambiguity_bindings_are_production_bound(ambiguity)
    for proof in AMBIGUITY_PROOFS:
        proof(ambiguity)
