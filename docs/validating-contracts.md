# Validate the contract before claiming coverage

A fault reaching production does not prove that your observation can see its
consequences. Start with one user-visible obligation and name the bad outcomes
you intend to distinguish: lost work, duplicate effects, contradictory success
and failure notifications, premature completion, or exhausted retries.

For each claim, record:

| Claim | Independent observation | Deliberate bad behavior | Expected diagnostic |
| --- | --- | --- | --- |
| An email is sent once | Provider inbox keyed by the logical message | Disable deduplication | Duplicate delivery |
| Completion is truthful | Stored status **and** success/error events for each participant | Revert the success guard | Changed pinned outcome |
| Retry eventually settles work | Outstanding obligation and provider receipt | Disable the production recovery tick | Work remains owed |

Use stable logical identities, not random task IDs or timestamps. Aggregate
success can hide a participant's false failure. A count can hide one missing
effect and another duplicated effect. A table copied from today's observations
is a regression baseline; it is not an independent specification of correctness.

When designing a proof, try two executions with the same final counters. In
one, the provider acts and classification then fails. In the other,
classification fails and the provider acts afterward. Both have one call and
one fault. Sampling the provider at the fault distinguishes the two. The same
test design applies to ownership (a different worker calls the hook) and
completion (the edit starts and then times out). Resolve expected values
from the arranged inputs before running either execution.

For a database ownership claim, exercise the database boundary directly.
For example, after rolling back to a savepoint, another connection can lock
a released row with `NOWAIT`. A generated history or a state-machine model
can explore longer sequences once the replay checks that observation.

## Check the detector in both directions

For generated contracts, declare an `ExtraProof` whose `run` is
`pytest_obligation.regression_controls.RegressionControl(binding=..., proof=...,
regression=..., match=...)`. The proof must be owned by the harness and the
binding's semantic commands must delegate to production. Each invocation needs
fresh state; a context-managed binding can roll back database rows and close
clients after each baseline, fault, and restoration run. Do not add an adopter
exception for a direct proof call merely to test sensitivity.

Setup and cleanup assertion failures raise `BindingScopeError`, preserving the
original cause. They never count as detection, even if their message happens
to match the expected regression diagnostic.

`pytest_obligation.regression_controls.assert_detects_regression` runs a check
on the working baseline, inside a context that introduces a regression, and
again after the context exits to verify that the baseline was restored:

```python
from pytest_obligation.regression_controls import assert_detects_regression

assert_detects_regression(
    check_delivery,  # Arrange fresh work, execute production, inspect effects.
    regression=deduplication_disabled,  # Context manager; restores behavior.
    match="duplicate delivery",  # The specific expected behavioral assertion.
)
```

The context must change the production path or an external dependency. Leave
the observer, expected result, and pinned findings unchanged. A reverted fix is
particularly useful when you claim to guard that fix. The helper accepts only
the matching assertion from the check; setup, cleanup and unrelated exceptions
propagate. Do not catch every failure and label it a reproduced bug.

For a contract with known gaps, use `assert_pinned_process_outcomes` or
`assert_pinned_outcomes` as the check. They pass when the existing findings stay
unchanged and fail when the deliberate regression changes a row. An unchanged
aggregate XFAIL is not evidence of regression detection. Run with the expected
failure marker removed when checking a newly reported defect's exact reason.

This control proves sensitivity to the behavior you introduced, not every
possible implementation defect. If a proposed control is invisible, improve
the observation, choose a control for the actual claim, or narrow the claim.
Do not silently bless the new result by regenerating the findings table.

## Own destructive test resources

Prefer the target project's disposable fixtures. For Redis, the library offers
`pytest_obligation.integrations.redis_server.redis_server`, a context manager
yielding a fresh Redis URL and stopping that process on exit. It requires the
Redis extra, a local `redis-server`, and POSIX. It never reuses a default URL.

For subprocesses or a whole pytest session:

```bash
python -m pytest_obligation.integrations.redis_server -- pytest path/to/contracts
```

This supplies `REDIS_URL` and a separate `CELERY_OWN_BROKER_URL` for server-wide
faults. It clears inherited Celery endpoint overrides so the test application
can derive separate worker databases from `REDIS_URL`. Tests must use these
endpoints. It is not a sandbox for code that ignores
them. The package's destructive self-tests refuse an ordinary direct invocation
unless `REDIS_URL` and `PYTEST_OBLIGATION_REDIS_RESET=1` explicitly authorize a
dedicated test server. Never infer ownership from localhost or a high database
number. Namespaced keys do not isolate server-wide configuration changes.

## Report what ran

- With `--due-work-summary`, `DECLARED` rows document exclusions separately
  from behavioral checks. Declaration calls complete normally for compatibility
  with pytest consumers that reject skipped tests. Without that option, pytest's
  ordinary pass count includes completed declarations; it is not a behavioral
  proof count. JSON coverage always excludes declarations from passing proofs;
  JUnit preserves their reasons in the `obligation_declaration` property.
  A decline with a real `prove` callback still executes and can fail.
- `--due-work-summary` includes each completed history stage's comparison:
  baseline, matching outcome, pinned divergence, changed outcome, or unreached
  fault. These are diagnostic rows, not additional passing tests. The same
  metadata travels through xdist and JUnit without serializing product values.
- Distinguish passing checks, known gaps, declarations, selection omissions,
  and environment failures. Include the command, exact revision, dependency
  versions, and the baseline/regression comparison supporting each claim.

The repository's `scripts/check_celery_regressions.py` demonstrates the method
with real workers and Redis. It pins Celery, reverses #10752 and #10759
individually, and compares the old observer with the corrected one. It does not
claim to validate Redis chord deduplication (#10919), which needs its own
duplicate-header control and observation.
