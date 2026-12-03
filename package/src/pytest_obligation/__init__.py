"""
Conformance proofs for due work: work a program records now and a worker
completes later.

Due work can be delayed, retried, lost, duplicated or recovered. This package
proves an application's real production code handles each of those histories
without the application writing the proofs. An adopter declares a contract that
binds its real selection, worker and state; the harness generates the proofs.
Adopters supply independent product observations and, where needed, expected
outcomes. The harness owns fault histories and invariant assertions.

Start here:

* :class:`ObligationContract` and :func:`due_work_contract_suite` — declare a
  disposition (:class:`Claim`, :class:`Decline`, :class:`NotApplicable`,
  :class:`KnownGap`) for every :class:`Profile` and get a pytest suite.
* :class:`Host` and :func:`configure` — what a framework supplies to the
  framework-free proofs; integrations under ``pytest_obligation.integrations``
  build hosts for particular frameworks.
* ``ARCHITECTURE.md`` for the layout and host contract, and
  ``docs/what-a-green-result-means.md`` for what a pass does and does not mean.

The core imports no framework. Everything re-exported here loads with only
pytest and pydantic installed.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("pytest-obligation")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"


from pytest_obligation.completion import (
    BoundedCompletion,
    DeliveryReplay,
    assert_completes_within,
    assert_delivery_replay,
)
from pytest_obligation.contract import (
    Adoption,
    Claim,
    ContractCase,
    ConvergenceFamily,
    Decline,
    DueWorkSource,
    ExternalIdentities,
    ExtraProof,
    KnownGap,
    NotApplicable,
    NotAssessed,
    ObligationContract,
    ObligationContractDesignError,
    Polling,
    Profile,
    SafetyContract,
    ScheduledSelection,
    contract_cases,
    contract_report,
    due_work_contract_suite,
    due_work_database,
    safety_contract_cases,
    safety_contract_suite,
    scheduled_selection_cases,
    scheduled_selection_suite,
    suite_cases,
)
from pytest_obligation.costs import (
    COST_BASELINE,
    COST_UPDATE_ENVIRONMENT,
    assert_statement_cost,
    marginal_statement_shapes,
    statement_shape,
    statement_shapes,
)
from pytest_obligation.crash_histories import (
    CallableDelivery,
    Delivery,
    ExternalCall,
    Findings,
    HandoffHistory,
    HistoriesDiverged,
    HistoryRun,
    assert_crash_at_every_commit_converges,
    assert_histories_converge,
    assert_pinned_outcomes,
)
from pytest_obligation.exemptions import exempt_due_work_suite
from pytest_obligation.gap_probes import (
    DisprovenCapability,
    LossDropsOnlyANotification,
    LossIsAbsorbedElsewhere,
    MissingReclaim,
    MissingScheduledConsumer,
)
from pytest_obligation.helpers import (
    assert_provider_call_holds_no_transaction,
    contract_params,
    undeclared,
)
from pytest_obligation.host import (
    Host,
    SelectionInspector,
    WorkerKiller,
    configure,
    current_host,
    hosted,
)
from pytest_obligation.parity import (
    FastPathParity,
    assert_fast_path_parity,
)
from pytest_obligation.profiles.acknowledged_effects import (
    ACKNOWLEDGED_EFFECT_PROOFS,
    AcknowledgedEffect,
    assert_acknowledged_effect_contract,
)
from pytest_obligation.profiles.automatic_recovery import (
    DUE_WORK_PROOFS,
    SELECTION_PROOFS,
    DueWorkSweep,
    InFlightExecution,
    OwedWorkVariant,
    assert_due_work_recovery_contract,
)
from pytest_obligation.profiles.bounded_ownership import (
    FENCED_OWNERSHIP_PROOFS,
    FencedOwnership,
    assert_fenced_ownership_contract,
)
from pytest_obligation.profiles.crash_ambiguity import (
    AMBIGUITY_PROOFS,
    AmbiguityAware,
    AmbiguityFault,
    assert_ambiguity_contract,
    assert_clean_refusal_before_provider_call_stays_retryable,
    assert_post_call_validation_failure_leaves_ambiguity,
)
from pytest_obligation.profiles.durable_retention import (
    RETENTION_PROOFS,
    Retention,
    assert_retention_contract,
    assert_retention_preserves_non_terminal_work,
)
from pytest_obligation.profiles.eventual_convergence import (
    CONVERGENT_WRITE_PROOFS,
    SNAPSHOT_PROOFS,
    ConvergentWrite,
    SupersededSnapshot,
    assert_concurrent_supersede_does_not_write,
    assert_convergent_write_contract,
    assert_superseded_snapshot_contract,
    assert_superseded_snapshot_does_not_write,
)
from pytest_obligation.profiles.fact_derived_obligations import (
    FIXED_EFFECT_DERIVED_PROOFS,
    STATE_DERIVED_PROOFS,
    FixedEffectDerived,
    StateDerived,
    assert_fixed_effect_derived_contract,
    assert_state_derived_contract,
)
from pytest_obligation.profiles.gated_execution import (
    ELIGIBILITY_PROOFS,
    ExecutionGate,
    assert_empty_eligibility_selections_return_empty,
)
from pytest_obligation.profiles.harmless_replay import (
    REPLAY_SAFETY_PROOFS,
    ReplayDiverged,
    ReplaySafeEffect,
    assert_replay_safety_contract,
)
from pytest_obligation.profiles.indivisible_admission import AdmissionAtomicity, AdmissionPublication
from pytest_obligation.profiles.job_retry_limits import (
    BOUNDED_RETRY_PROOFS,
    CLASSIFIED_FAILURE_PROOFS,
    PERSISTENT_RETRY_PROOFS,
    BoundedRetry,
    ClassifiedFailure,
    FailureClass,
    PersistentRetry,
    assert_bounded_retry_contract,
    assert_classified_failure_contract,
    assert_persistent_retry_contract,
)

__all__ = [
    "BoundedCompletion",
    "DeliveryReplay",
    "assert_completes_within",
    "assert_delivery_replay",
    # Cost contracts.
    "COST_BASELINE",
    "COST_UPDATE_ENVIRONMENT",
    "assert_statement_cost",
    "marginal_statement_shapes",
    "statement_shape",
    "statement_shapes",
    "AdmissionAtomicity",
    "AdmissionPublication",
    "__version__",
    "exempt_due_work_suite",
    # Contract layer.
    "Adoption",
    "Claim",
    "ContractCase",
    "Decline",
    "ObligationContract",
    "ObligationContractDesignError",
    "DueWorkSource",
    "ExternalIdentities",
    "ExtraProof",
    "KnownGap",
    "NotApplicable",
    "Polling",
    "Profile",
    "SafetyContract",
    "NotAssessed",
    "ConvergenceFamily",
    "ScheduledSelection",
    "contract_cases",
    "contract_report",
    "due_work_contract_suite",
    "due_work_database",
    "safety_contract_cases",
    "safety_contract_suite",
    "scheduled_selection_cases",
    "scheduled_selection_suite",
    "suite_cases",
    # Host.
    "Host",
    "SelectionInspector",
    "WorkerKiller",
    "configure",
    "current_host",
    "hosted",
    # Helpers.
    "assert_provider_call_holds_no_transaction",
    "contract_params",
    "undeclared",
    # Gap probes.
    "DisprovenCapability",
    "LossIsAbsorbedElsewhere",
    "LossDropsOnlyANotification",
    "MissingReclaim",
    "MissingScheduledConsumer",
    # Crash histories.
    "CallableDelivery",
    "Delivery",
    "ExternalCall",
    "Findings",
    "HandoffHistory",
    "HistoriesDiverged",
    "HistoryRun",
    "assert_crash_at_every_commit_converges",
    "assert_histories_converge",
    "assert_pinned_outcomes",
    # Profile A: automatic recovery.
    "DUE_WORK_PROOFS",
    "SELECTION_PROOFS",
    "DueWorkSweep",
    "InFlightExecution",
    "OwedWorkVariant",
    "assert_due_work_recovery_contract",
    # Profile B: bounded ownership.
    "FENCED_OWNERSHIP_PROOFS",
    "FencedOwnership",
    "assert_fenced_ownership_contract",
    # Fast-path parity.
    "FastPathParity",
    "assert_fast_path_parity",
    # Profile C: crash ambiguity.
    "AMBIGUITY_PROOFS",
    "AmbiguityAware",
    "AmbiguityFault",
    "assert_ambiguity_contract",
    "assert_clean_refusal_before_provider_call_stays_retryable",
    "assert_post_call_validation_failure_leaves_ambiguity",
    # Profile D: durable retention.
    "RETENTION_PROOFS",
    "Retention",
    "assert_retention_contract",
    "assert_retention_preserves_non_terminal_work",
    # Profile E: eventual convergence.
    "CONVERGENT_WRITE_PROOFS",
    "SNAPSHOT_PROOFS",
    "ConvergentWrite",
    "SupersededSnapshot",
    "assert_concurrent_supersede_does_not_write",
    "assert_convergent_write_contract",
    "assert_superseded_snapshot_contract",
    "assert_superseded_snapshot_does_not_write",
    # Execution eligibility: blocked work stays owed and is neither run early nor forgotten.
    "ELIGIBILITY_PROOFS",
    "ExecutionGate",
    "assert_empty_eligibility_selections_return_empty",
    # Profile F: fact-derived obligations.
    "STATE_DERIVED_PROOFS",
    "FixedEffectDerived",
    "FIXED_EFFECT_DERIVED_PROOFS",
    "assert_fixed_effect_derived_contract",
    "StateDerived",
    "assert_state_derived_contract",
    # Execution safety.
    "BOUNDED_RETRY_PROOFS",
    "ACKNOWLEDGED_EFFECT_PROOFS",
    "AcknowledgedEffect",
    "assert_acknowledged_effect_contract",
    "CLASSIFIED_FAILURE_PROOFS",
    "PERSISTENT_RETRY_PROOFS",
    "REPLAY_SAFETY_PROOFS",
    "BoundedRetry",
    "ClassifiedFailure",
    "FailureClass",
    "PersistentRetry",
    "ReplaySafeEffect",
    "ReplayDiverged",
    "assert_bounded_retry_contract",
    "assert_classified_failure_contract",
    "assert_persistent_retry_contract",
    "assert_replay_safety_contract",
]
