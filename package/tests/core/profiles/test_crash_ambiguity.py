"""
The ambiguity proofs (profile C), pointed at implementations we control.

Same discipline as the other harness self-test modules: a minimal conforming
in-memory implementation passes all six proofs, and each deliberately broken
variant fails exactly the invariant it breaks. The in-memory rows stand in for
the adopter's ``AmbiguityAware`` binding — the seam under test is the proofs,
not any real application domain.

The profile's pivot — invariants 2 and 3 are unsatisfiable together unless the
attempt is committed before the provider call — is exercised directly: the
degenerate that marks everything ambiguous and the one that retries everything
each fail their half of the pair.
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest

from pytest_obligation.profiles.crash_ambiguity import (
    AMBIGUITY_PROOFS,
    AmbiguityAware,
    assert_ambiguity_bindings_are_production_bound,
    assert_ambiguity_contract,
    assert_ambiguity_is_not_resolved_by_blind_retry,
    assert_attempt_is_recorded_before_the_provider_call,
    assert_dead_claim_with_open_attempt_is_ambiguous,
    assert_dead_claim_without_attempt_is_retryable,
    assert_late_evidence_resolves_ambiguity,
    assert_ordinary_due_work_is_production_bound,
    assert_terminal_is_monotonic,
)
from pytest_obligation.references.in_memory import (
    REFERENCE_TERMINAL_STATES as _TERMINAL,
)
from pytest_obligation.references.in_memory import (
    InMemoryMachine as _InMemoryMachine,
)

# The conforming machine lives in harness.due_work.references — root-owned, because the
# binding guard rejects a test-module implementation that reaches no
# production code (see test_the_binding_guard_rejects_a_test_module_machine).
# The broken variants stay here: they run against individual behavioral
# proofs, where no binding guard is involved.


def _binding(machine: _InMemoryMachine) -> AmbiguityAware:
    return AmbiguityAware(
        name="in-memory reference machine",
        claim=machine.claim,
        start_attempt=machine.start_attempt,
        open_attempt=machine.open_attempt,
        expire_lease=machine.expire_lease,
        resolve_stalled=machine.resolve_stalled,
        ambiguous_disposition="MARK_UNKNOWN",
        retryable_disposition="REARM_READY",
        state_of=machine.state_of,
        ambiguous_state="UNKNOWN",
        terminal_states=_TERMINAL,
        apply_late_evidence=machine.apply_late_evidence,
        due_work_ids=machine.due_work_ids,
    )


class _FakeManager(list[int]):
    def due_for_retry(self) -> "_FakeManager":
        return self

    def filter(self, *args, **kwargs) -> "_FakeManager":
        return self

    def values_list(self, *fields, **kwargs) -> "_FakeManager":
        return self


class _FakeModel:
    objects = _FakeManager()


def _copied_due_work_query() -> set[int]:
    return set(_FakeModel.objects.filter(state__in=("READY", "RETRYABLE")).values_list("id", flat=True))


def test_profile_c_accepts_a_forwarder_to_a_production_selection() -> None:
    machine = _InMemoryMachine()
    binding = _binding(machine).model_copy(
        update={"due_work_ids": lambda: _FakeModel.objects.due_for_retry().values_list("id", flat=True)}
    )
    assert_ordinary_due_work_is_production_bound(binding)


@pytest.mark.parametrize(
    "copied_selection",
    [
        lambda: set(_FakeModel.objects.filter(state="READY").values_list("id", flat=True)),
        _copied_due_work_query,
    ],
    ids=("inline-copy", "helper-indirection"),
)
def test_profile_c_rejects_a_test_authored_due_work_selection(copied_selection: Callable[[], object]) -> None:
    machine = _InMemoryMachine()
    binding = _binding(machine).model_copy(update={"due_work_ids": copied_selection})

    with pytest.raises(AssertionError, match=r"due_work_ids.*test code.*filter"):
        assert_ordinary_due_work_is_production_bound(binding)


class _RecordsTheAttemptAfterTheCall(_InMemoryMachine):
    """
    Breaks invariant 1: the attempt is only visible once the provider replied.

    A crash during the call is then indistinguishable from a crash before it —
    which silently turns every ambiguous death into a blind retry.
    """

    def start_attempt(self, row_id: int, token: UUID) -> object:
        return object()  # nothing recorded


class _MarksEverythingAmbiguous(_InMemoryMachine):
    """Breaks invariant 3: safe but useless — nothing is ever retried."""

    def resolve_stalled(self, row_id: int) -> str:
        self.rows[row_id].state = "UNKNOWN"
        return "MARK_UNKNOWN"


class _RetriesEverything(_InMemoryMachine):
    """Breaks invariant 2: a maybe-applied effect is re-run blind."""

    def resolve_stalled(self, row_id: int) -> str:
        self.rows[row_id].state = "READY"
        return "REARM_READY"


class _RedispatchesAmbiguousRows(_InMemoryMachine):
    """Breaks invariant 4: UNKNOWN rows show up as ordinary due work."""

    def due_work_ids(self) -> set[int]:
        return {row_id for row_id, row in self.rows.items() if row.state in ("READY", "UNKNOWN")}


class _NeverResolvesAmbiguity(_InMemoryMachine):
    """Breaks invariant 5: ambiguity is a permanent leak."""

    def apply_late_evidence(self, row_id: int) -> str:
        return self.rows[row_id].state


class _ReopensSettledWork(_InMemoryMachine):
    """Breaks invariant 6: re-applied evidence moves a terminal row."""

    def apply_late_evidence(self, row_id: int) -> str:
        row = self.rows[row_id]
        row.state = "SENT" if row.state != "SENT" else "READY"
        return row.state


def _verdicts(make_machine: Callable[[], _InMemoryMachine]) -> set[str]:
    failed: set[str] = set()
    for proof in AMBIGUITY_PROOFS:
        try:
            proof(_binding(make_machine()))
        except AssertionError:
            failed.add(proof.__name__)
    return failed


def test_the_conforming_machine_passes_every_proof() -> None:
    assert_ambiguity_contract(_binding(_InMemoryMachine()))


@pytest.mark.parametrize(
    ("make_machine", "expected_failures"),
    [
        pytest.param(
            _RecordsTheAttemptAfterTheCall,
            {
                assert_attempt_is_recorded_before_the_provider_call.__name__,
                # With no attempt ever visible, a dead mid-call claim resolves
                # as retryable — which is invariant 2's failure, observed from
                # the recovery side. The pair failing together is the point:
                # attempt-before-call is what makes them separable. Proofs 4
                # and 5 fail on their setup for the same reason — they need an
                # ambiguous row and this machine can never produce one.
                assert_dead_claim_with_open_attempt_is_ambiguous.__name__,
                assert_ambiguity_is_not_resolved_by_blind_retry.__name__,
                assert_late_evidence_resolves_ambiguity.__name__,
            },
            id="attempt-recorded-too-late",
        ),
        pytest.param(
            _MarksEverythingAmbiguous,
            {assert_dead_claim_without_attempt_is_retryable.__name__},
            id="everything-ambiguous",
        ),
        pytest.param(
            _RetriesEverything,
            {
                assert_dead_claim_with_open_attempt_is_ambiguous.__name__,
                # 4 and 5 need an ambiguous row to exist; a machine that
                # retries everything cannot supply one, so they fail on setup.
                assert_ambiguity_is_not_resolved_by_blind_retry.__name__,
                assert_late_evidence_resolves_ambiguity.__name__,
            },
            id="everything-retried",
        ),
        pytest.param(
            _RedispatchesAmbiguousRows,
            {assert_ambiguity_is_not_resolved_by_blind_retry.__name__},
            id="ambiguous-rows-redispatched",
        ),
        pytest.param(
            _NeverResolvesAmbiguity,
            {
                assert_late_evidence_resolves_ambiguity.__name__,
                # 6 needs evidence that settles; with none, its setup fails.
                assert_terminal_is_monotonic.__name__,
            },
            id="ambiguity-never-resolves",
        ),
        pytest.param(
            _ReopensSettledWork,
            {assert_terminal_is_monotonic.__name__},
            id="terminal-reopened",
        ),
    ],
)
def test_each_broken_machine_fails_exactly_its_own_proofs(
    make_machine: Callable[[], _InMemoryMachine], expected_failures: set[str]
) -> None:
    assert _verdicts(make_machine) == expected_failures


def test_the_binding_guard_rejects_a_test_module_machine() -> None:
    """
    Profile C's counterfeit is a test-module state machine like the reference:
    it passes every behavioral proof while the production reaper does none of
    it. The composite runs the guard against the root-owned reference (above);
    the same transition authored in a test module must be rejected.
    """

    class _TestModuleMachine(_InMemoryMachine):
        def resolve_stalled(self, row_id: int) -> str:
            row = self.rows[row_id]
            if row.open_attempt is not None:
                row.state = "UNKNOWN"
                return "MARK_UNKNOWN"
            row.state = "READY"
            return "REARM_READY"

    with pytest.raises(AssertionError, match="resolve_stalled.*references no production"):
        assert_ambiguity_bindings_are_production_bound(_binding(_TestModuleMachine()))


def test_refusing_reapplication_by_raising_is_a_legitimate_design() -> None:
    """Invariant 6 accepts an implementation that raises on a second application."""

    class _RaisesOnReapplication(_InMemoryMachine):
        def apply_late_evidence(self, row_id: int) -> str:
            row = self.rows[row_id]
            if row.state in _TERMINAL:
                raise RuntimeError("already settled")
            row.state = "SENT"
            return row.state

    assert_terminal_is_monotonic(_binding(_RaisesOnReapplication()))


def _fault(transition, *, post=False, wired=True):
    from unittest.mock import Mock, patch

    from pytest_obligation import AmbiguityFault

    calls = []
    seam = Mock()

    def run(row_id, token):
        if post:
            calls.append(row_id)
        if wired:
            try:
                seam.check()
            finally:
                transition(row_id, token)

    return AmbiguityFault(
        run=run,
        inject=lambda fail: patch.object(seam, "check", side_effect=lambda: fail(ValueError("injected"))),
        provider_calls=lambda: len(calls),
    )


def test_clean_refusal_before_provider_call_accepts_retryable_and_rejects_stranded_ambiguity() -> None:
    from pytest_obligation.models import ObligationContractDesignError
    from pytest_obligation.profiles.crash_ambiguity import assert_clean_refusal_before_provider_call_stays_retryable

    machine = _InMemoryMachine()
    with pytest.raises(ObligationContractDesignError, match="refuse_before_provider_call"):
        assert_clean_refusal_before_provider_call_stays_retryable(_binding(machine))

    def clean_refusal(row_id: int, _token: UUID) -> None:
        machine.rows[row_id].state = "READY"

    assert_clean_refusal_before_provider_call_stays_retryable(
        _binding(machine).model_copy(update={"refuse_before_provider_call": _fault(clean_refusal)})
    )

    def buggy_pre_inserts_attempt(row_id: int, token: UUID) -> None:
        machine.start_attempt(row_id, token)

    with pytest.raises(AssertionError, match="pre-call refusal left an OPEN attempt"):
        assert_clean_refusal_before_provider_call_stays_retryable(
            _binding(machine).model_copy(update={"refuse_before_provider_call": _fault(buggy_pre_inserts_attempt)})
        )

    def buggy_marks_unknown(row_id: int, _token: UUID) -> None:
        machine.rows[row_id].state = "UNKNOWN"

    with pytest.raises(AssertionError, match="pre-call refusal landed the row in 'UNKNOWN'"):
        assert_clean_refusal_before_provider_call_stays_retryable(
            _binding(machine).model_copy(update={"refuse_before_provider_call": _fault(buggy_marks_unknown)})
        )


def test_post_call_validation_failure_accepts_ambiguity_and_rejects_blind_retry() -> None:
    from pytest_obligation.models import ObligationContractDesignError
    from pytest_obligation.profiles.crash_ambiguity import assert_post_call_validation_failure_leaves_ambiguity

    machine = _InMemoryMachine()
    with pytest.raises(ObligationContractDesignError, match="fail_classification_once"):
        assert_post_call_validation_failure_leaves_ambiguity(_binding(machine))

    def raising_classification(_row_id: int, _token: UUID) -> None:
        pass  # The injected classifier error propagates.

    assert_post_call_validation_failure_leaves_ambiguity(
        _binding(machine).model_copy(update={"fail_classification_once": _fault(raising_classification, post=True)})
    )

    def buggy_retries_on_classification_error(row_id: int, _token: UUID) -> None:
        machine.rows[row_id].state = "READY"

    with pytest.raises(AssertionError, match="returned the row to ordinary due work"):
        assert_post_call_validation_failure_leaves_ambiguity(
            _binding(machine).model_copy(
                update={"fail_classification_once": _fault(buggy_retries_on_classification_error, post=True)}
            )
        )


@pytest.mark.parametrize(
    ("field", "proof", "post"),
    [
        ("refuse_before_provider_call", assert_dead_claim_without_attempt_is_retryable, False),
        ("fail_classification_once", assert_dead_claim_with_open_attempt_is_ambiguous, True),
    ],
)
def test_generated_profile_c_proofs_reject_unwired_faults(field, proof, post):
    from pytest_obligation.contract import _binding_proofs

    assert proof in _binding_proofs("ambiguity")
    example = _binding(_InMemoryMachine()).model_copy(
        update={field: _fault(lambda row, token: None, post=post, wired=False)}
    )
    with pytest.raises(AssertionError, match="must fire exactly once"):
        proof(example)


def test_generated_profile_c_contract_cases_exercise_opt_in_fault_proofs() -> None:
    from pytest_obligation.contract import Claim, ObligationContract, Profile, contract_cases
    from tests.core.contract.declarations import dispositions

    def _profile_c_cases(*, pre_mode: str, post_mode: str) -> dict[str, Any]:
        def ambiguity_factory() -> AmbiguityAware:
            # ARRANGE: fresh in-memory machine with opt-in pre-call and post-call faults.
            # REAL PRODUCTION: harness reference InMemoryMachine transitions and selection.
            # EXTERNAL SEAM: PoisonSwitch injects pre-call refusal and post-call classification failure.
            # OBSERVE: open_attempt, state_of, due_work_ids and provider_calls assertions.
            machine = _InMemoryMachine()
            if pre_mode == "ok":
                pre_fault = machine.pre_call_refusal_fault()
            else:
                pre_fault = _fault(
                    lambda row_id, token: machine.start_attempt(row_id, token) if pre_mode == "broken" else None,
                    post=False,
                    wired=pre_mode != "unwired",
                )
            if post_mode == "ok":
                post_fault = machine.post_call_classification_fault()
            else:

                def broken_post(row_id: int, _token: UUID) -> None:
                    machine.rows[row_id].state = "READY"

                post_fault = _fault(broken_post, post=True, wired=post_mode != "unwired")
            return _binding(machine).model_copy(
                update={
                    "refuse_before_provider_call": pre_fault,
                    "fail_classification_once": post_fault,
                }
            )

        contract = ObligationContract(
            name="profile c opt-in faults",
            profiles=dispositions(C=Claim()),
            ambiguity=ambiguity_factory,
        )
        return {p.id: p.values[0] for p in contract_cases(contract) if p.values[0].profile is Profile.C}

    passing = _profile_c_cases(pre_mode="ok", post_mode="ok")
    assert "C-assert_dead_claim_without_attempt_is_retryable" in passing
    assert "C-assert_dead_claim_with_open_attempt_is_ambiguous" in passing
    for case in passing.values():
        case.run()

    unwired_pre = _profile_c_cases(pre_mode="unwired", post_mode="ok")
    with pytest.raises(AssertionError, match="must fire exactly once"):
        unwired_pre["C-assert_dead_claim_without_attempt_is_retryable"].run()

    broken_pre = _profile_c_cases(pre_mode="broken", post_mode="ok")
    with pytest.raises(AssertionError, match="pre-call refusal left an OPEN attempt"):
        broken_pre["C-assert_dead_claim_without_attempt_is_retryable"].run()

    unwired_post = _profile_c_cases(pre_mode="ok", post_mode="unwired")
    with pytest.raises(AssertionError, match="must fire exactly once"):
        unwired_post["C-assert_dead_claim_with_open_attempt_is_ambiguous"].run()

    broken_post = _profile_c_cases(pre_mode="ok", post_mode="broken")
    with pytest.raises(AssertionError, match="returned the row to ordinary due work"):
        broken_post["C-assert_dead_claim_with_open_attempt_is_ambiguous"].run()


@pytest.mark.parametrize(("state", "reason"), [("SENT", "terminal state"), ("CLAIMED", "absent from ordinary retry")])
def test_refusal_cannot_be_settled_or_stranded_under_a_retryable_disposition(state, reason) -> None:
    from pytest_obligation.profiles.crash_ambiguity import assert_clean_refusal_before_provider_call_stays_retryable

    machine = _InMemoryMachine()

    def lose_work(row):
        machine.rows[row].state = state
        return "REARM_READY"

    binding = _binding(machine).model_copy(
        update={
            "resolve_stalled": lose_work,
            "refuse_before_provider_call": _fault(lambda row, token: None),
        }
    )
    with pytest.raises(AssertionError, match=reason):
        assert_clean_refusal_before_provider_call_stays_retryable(binding)


def test_one_provider_call_after_the_classifier_fault_cannot_prove_post_call_failure() -> None:
    from unittest.mock import Mock, patch

    from pytest_obligation import AmbiguityFault
    from pytest_obligation.profiles.crash_ambiguity import assert_post_call_validation_failure_leaves_ambiguity

    provider = Mock()
    classifier = Mock()

    def reversed_order(row, token):
        try:
            classifier.check()
        finally:
            provider.send()

    fault = AmbiguityFault(
        run=reversed_order,
        provider_calls=lambda: provider.send.call_count,
        inject=lambda fail: patch.object(classifier, "check", side_effect=lambda: fail(ValueError("bad reply"))),
    )
    with pytest.raises(AssertionError, match="at the fault"):
        assert_post_call_validation_failure_leaves_ambiguity(
            _binding(_InMemoryMachine()).model_copy(update={"fail_classification_once": fault})
        )


def test_clean_refusal_can_schedule_backoff_without_another_reaper_pass():
    from pytest_obligation.profiles.crash_ambiguity import assert_clean_refusal_before_provider_call_stays_retryable

    machine = _InMemoryMachine()
    now = [0]

    def backoff(row, token):
        machine.rows[row].state = "READY"

    def advance(row):
        now[0] = 10

    binding = _binding(machine).model_copy(
        update={
            "refuse_before_provider_call": _fault(backoff),
            "advance_to_retry": advance,
            "due_work_ids": lambda: machine.due_work_ids() if now[0] >= 10 else set(),
            "resolve_stalled": lambda row: pytest.fail("the refusal already scheduled its retry"),
        }
    )
    assert_clean_refusal_before_provider_call_stays_retryable(binding)
