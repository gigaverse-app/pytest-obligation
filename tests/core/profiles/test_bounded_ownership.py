"""
The fenced-ownership proofs (profile B), pointed at implementations we control.

A proof that no implementation can fail measures nothing, and a proof that
fails the wrong implementations is worse. So every proof in
`pytest_obligation.profiles.bounded_ownership` is run here in both
directions: a minimal in-memory owner that conforms passes all of them, and a
family of deliberately broken owners each fails *exactly* the invariant it
breaks and no other.

The in-memory owner stands in for a domain's ownership mechanics — the seam it
replaces is the adopter's `FencedOwnership` binding, not any real application model.
It exists because the discrimination question ("does this proof catch the
defect it hunts, and only that one?") is a property of the proofs, so it must
be answerable without a database and without borrowing some domain's tables.
The DB-coupled proof `assert_claim_is_exclusive_across_connections`, whose broken
direction is a genuine data race, is run here against a locked claim (passes),
a claim made non-atomic by a deterministic rendezvous, a racer that never
returns, and a racer that raises (each fails, with its own message). Real row
locking gets its coverage from adopters.
"""

import threading
from collections.abc import Callable, Iterator
from uuid import UUID, uuid4

import pytest

from pytest_obligation.host import race_timeout
from pytest_obligation.models import ObligationContractDesignError
from pytest_obligation.profiles.bounded_ownership import (
    FENCED_OWNERSHIP_PROOFS,
    FencedOwnership,
    assert_claim_is_exclusive,
    assert_claim_is_exclusive_across_connections,
    assert_current_token_renewal_is_accepted,
    assert_current_token_write_is_accepted,
    assert_expired_lease_permits_reclaim,
    assert_fence_rotates_through_recovery,
    assert_fenced_ownership_contract,
    assert_lease_renewal_is_fenced,
    assert_live_lease_blocks_reclaim,
    assert_ownership_bindings_are_production_bound,
    assert_ownership_transitions_are_production_bound,
    assert_release_returns_the_row_unspent,
    assert_stale_token_is_rejected,
    assert_the_lease_outlives_the_work,
)
from pytest_obligation.references.in_memory import (
    REFERENCE_LEASE_SECONDS as _LEASE_SECONDS,
)
from pytest_obligation.references.in_memory import (
    InMemoryOwner as _InMemoryOwner,
)

# The conforming owner lives in harness.due_work.references — root-owned, because the
# binding guard rejects a test-module implementation that reaches no
# production code, and rejecting it is exactly what this file's
# test_the_binding_guard_rejects_a_test_module_owner pins. The broken variants
# stay here: they run against individual behavioral proofs, where no binding
# guard is involved.


def _binding(owner: _InMemoryOwner, *, observe: bool = True) -> FencedOwnership:
    return FencedOwnership(
        name="in-memory reference owner",
        make_claimable=owner.make_claimable,
        claim=owner.claim,
        fenced_write=owner.fenced_write,
        other_fenced_writes={"retry": owner.fenced_retry},
        renew_lease=owner.renew_lease,
        expire_lease=owner.expire_lease,
        reclaim_stalled=owner.reclaim_stalled,
        release_unchanged=owner.release_unchanged,
        observe=owner.observe if observe else None,
    )


class _DoubleClaims(_InMemoryOwner):
    """Breaks invariant 1: the claim ignores state, so a row is claimed twice."""

    def claim(self) -> tuple[int, UUID] | None:
        for row_id, row in sorted(self.rows.items()):
            row.state = "CLAIMED"
            row.token = self._issue_token()
            row.lease_expires_at = self.clock + _LEASE_SECONDS
            return (row_id, row.token)
        return None


class _ReusesTokens(_InMemoryOwner):
    """
    Breaks invariant 2: the fence never rotates.

    Expected to take the stale-token proofs down with it: when re-claiming
    issues the same token, a superseded owner's token *is* the current one, so
    stale writes and stale renewals are structurally indistinguishable from
    legitimate ones. That knock-on is the whole argument for rotation.
    """

    _FIXED = uuid4()

    def _issue_token(self) -> UUID:
        return self._FIXED


class _RefusesEverything(_InMemoryOwner):
    """Breaks 3a/6a: the fence never lets even the rightful owner through."""

    def fenced_write(self, row_id: int, token: UUID) -> bool:
        return False

    def renew_lease(self, row_id: int, token: UUID) -> bool:
        return False


class _DoesNothing(_InMemoryOwner):
    """
    The degenerate that once passed the whole profile: bindings return None.

    ``None`` used to read as a refusal, so an owner whose fenced operations did
    nothing at all satisfied every invariant. It must now fail the stale-token
    proofs (None is not a refusal) and, with ``observe``, the acceptance proofs
    too (nothing changed).
    """

    def fenced_write(self, row_id: int, token: UUID):  # type: ignore[override]
        return None

    def renew_lease(self, row_id: int, token: UUID):  # type: ignore[override]
        return None


class _ReportsSuccessWritesNothing(_InMemoryOwner):
    """Breaks 3a/6a only under ``observe``: success is reported, no effect lands."""

    def fenced_write(self, row_id: int, token: UUID) -> bool:
        return token == self.rows[row_id].token

    def renew_lease(self, row_id: int, token: UUID) -> bool:
        return token == self.rows[row_id].token


class _RefusesAfterWriting(_InMemoryOwner):
    """Breaks 3/6 under ``observe``: the guard reports failure after the write."""

    def fenced_write(self, row_id: int, token: UUID) -> bool:
        row = self.rows[row_id]
        row.state = "RETRYABLE"
        row.lease_expires_at = None
        return token == row.token

    def renew_lease(self, row_id: int, token: UUID) -> bool:
        row = self.rows[row_id]
        # Extend from the current deadline rather than the (never-advancing)
        # simulated clock, so the premature write is observable.
        row.lease_expires_at = (row.lease_expires_at or self.clock) + _LEASE_SECONDS
        return token == row.token


class _AcceptsStaleTokens(_InMemoryOwner):
    """Breaks invariants 3 and 6: the fence is decorative."""

    def fenced_write(self, row_id: int, token: UUID) -> bool:
        row = self.rows[row_id]
        row.state = "RETRYABLE"
        row.lease_expires_at = None
        return True

    def renew_lease(self, row_id: int, token: UUID) -> bool:
        self.rows[row_id].lease_expires_at = self.clock + _LEASE_SECONDS
        return True


class _FencesOnlyTheFinish(_InMemoryOwner):
    """Breaks invariant 3 for its second write only: a stale owner can still send the row back."""

    def fenced_retry(self, row_id: int, token: UUID) -> bool:
        row = self.rows[row_id]
        row.state = "READY"
        row.lease_expires_at = None
        return True


class _ReaperIgnoresTheLease(_InMemoryOwner):
    """Breaks invariant 4: a live owner's row is taken from under it."""

    def reclaim_stalled(self, row_id: int) -> str | None:
        self._rearm(self.rows[row_id])
        return "REARMED"


class _ReaperNeverReclaims(_InMemoryOwner):
    """Breaks invariant 5: a dead owner strands its row forever."""

    def reclaim_stalled(self, row_id: int) -> str | None:
        return None


class _KeepsTokenThroughReclaim(_InMemoryOwner):
    """
    Breaks invariants 3 and 6 in the window recovery opens: the reaper re-arms
    the row but leaves the dead owner's token current until the next claim.

    This was the reference owner itself before #217. The stale
    proofs used to claim again right after reclaiming, so they only ever tried
    the old token once it had been rotated, and never saw this window. A worker
    that wakes up in it can renew a lease on a READY row or write it to
    RETRYABLE, where neither claim() nor the reaper will ever pick it up.
    """

    def reclaim_stalled(self, row_id: int) -> str | None:
        row = self.rows[row_id]
        if row.state == "CLAIMED" and row.lease_expires_at is not None and row.lease_expires_at < self.clock:
            row.state = "READY"
            return "REARMED"
        return None

    def fenced_retry(self, row_id: int, token: UUID) -> bool:
        row = self.rows[row_id]
        if token != row.token:
            return False
        row.state = "READY"
        row.lease_expires_at = None
        return True

    def release_unchanged(self, row_id: int, token: UUID) -> bool:
        return self.fenced_retry(row_id, token)


class _ReleaseStrandsTheRow(_InMemoryOwner):
    """Breaks the release proof: stepping aside does not make the row claimable."""

    def release_unchanged(self, row_id: int, token: UUID) -> bool:
        return token == self.rows[row_id].token


class _ClaimsTheOldestWaitingRow(_InMemoryOwner):
    """
    Conforming, but FIFO: a claim takes the row that has waited longest, not the lowest id.

    That is how a plain queue (rq), a priority-then-id queue (procrastinate) or a
    design that re-arms by re-enqueueing behaves: a row the reaper hands back goes
    to the back, behind rows that were already waiting. A row joins the queue the
    first time a claim sees it waiting, as a polling consumer would.
    """

    def __init__(self) -> None:
        super().__init__()
        self.waiting: list[int] = []

    def claim(self) -> tuple[int, UUID] | None:
        self.waiting += [
            row_id for row_id, row in sorted(self.rows.items()) if row.state == "READY" and row_id not in self.waiting
        ]
        if not self.waiting:
            return None
        row_id = self.waiting.pop(0)
        row = self.rows[row_id]
        row.state = "CLAIMED"
        row.token = self._issue_token()
        row.lease_expires_at = self.clock + _LEASE_SECONDS
        return (row_id, row.token)


class _ClaimsTheOldestAndHonoursReapedTokens(_ClaimsTheOldestWaitingRow):
    """
    Breaks invariant 3 only after the next claim: once the row is owned again,
    ``fenced_write`` accepts every token ever issued for it.

    The fence rotates and a re-armed row refuses everyone, so only the window
    "after another worker claimed the row" can catch it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.issued: dict[int, set[UUID]] = {}

    def claim(self) -> tuple[int, UUID] | None:
        claimed = super().claim()
        if claimed is not None:
            self.issued.setdefault(claimed[0], set()).add(claimed[1])
        return claimed

    def fenced_write(self, row_id: int, token: UUID) -> bool:
        row = self.rows[row_id]
        if row.state != "CLAIMED" or token not in self.issued.get(row_id, set()):
            return False
        row.state = "RETRYABLE"
        row.lease_expires_at = None
        return True


def _run_every_proof_on_one_instance(owner: _InMemoryOwner) -> None:
    """
    The behavioral half of ``assert_fenced_ownership_contract``, on ONE owner, in its order.

    That is how an adopter runs it: each proof inherits the rows the previous ones
    left behind. The composite itself is not called because its binding guard
    rejects any owner authored in a test module before a behavioral proof runs.
    """
    binding = _binding(owner)
    for proof in FENCED_OWNERSHIP_PROOFS:
        proof(binding)


def test_a_fifo_owner_passes_every_proof_on_one_instance() -> None:
    """Rows earlier proofs leave waiting must not make a conforming FIFO owner fail."""
    _run_every_proof_on_one_instance(_ClaimsTheOldestWaitingRow())


def test_the_stale_token_proof_reclaims_the_reaped_row_whatever_the_claim_order() -> None:
    """
    Regression: the re-claim must reach the reaped row itself.

    Earlier proofs leave rows waiting (a retry returns one to READY), so on a FIFO
    owner the next claim takes one of those, not the row the reaper just handed
    back. The proof then tried the dead owner's token on a row nobody owned, saw
    it refused, and never tested the window after another worker claimed it. The
    lowest-id reference owner hid this because its claim happens to take the
    reaped row first, and the per-proof self-tests build a fresh owner each time.
    """
    with pytest.raises(AssertionError, match="fenced_write after another worker claimed the row"):
        _run_every_proof_on_one_instance(_ClaimsTheOldestAndHonoursReapedTokens())


def _verdicts(make_owner: Callable[[], _InMemoryOwner], *, observe: bool = True) -> set[str]:
    """The names of the proofs a fresh instance of ``make_owner`` fails."""
    failed: set[str] = set()
    for proof in FENCED_OWNERSHIP_PROOFS:
        try:
            proof(_binding(make_owner(), observe=observe))
        except AssertionError:
            failed.add(proof.__name__)
    return failed


def test_the_conforming_owner_passes_every_proof() -> None:
    assert_fenced_ownership_contract(_binding(_InMemoryOwner()))


def test_the_conforming_owner_passes_without_observe_too() -> None:
    """``observe`` is optional; its absence must not turn passes into failures."""
    assert_fenced_ownership_contract(_binding(_InMemoryOwner(), observe=False))


@pytest.mark.parametrize(
    ("make_owner", "expected_failures"),
    [
        pytest.param(
            _DoubleClaims,
            {assert_claim_is_exclusive.__name__},
            id="double-claim",
        ),
        pytest.param(
            _ReusesTokens,
            {
                assert_fence_rotates_through_recovery.__name__,
                # A non-rotating fence cannot reject stale writers: the stale
                # token is still the current one. See the class docstring.
                assert_stale_token_is_rejected.__name__,
                assert_lease_renewal_is_fenced.__name__,
            },
            id="fence-never-rotates",
        ),
        pytest.param(
            _RefusesEverything,
            {
                assert_current_token_write_is_accepted.__name__,
                assert_current_token_renewal_is_accepted.__name__,
            },
            id="refuses-everything",
        ),
        pytest.param(
            _AcceptsStaleTokens,
            {
                assert_stale_token_is_rejected.__name__,
                assert_lease_renewal_is_fenced.__name__,
            },
            id="fence-is-decorative",
        ),
        pytest.param(
            _FencesOnlyTheFinish,
            {assert_stale_token_is_rejected.__name__},
            id="fence-guards-only-the-finish",
        ),
        pytest.param(
            _ReaperIgnoresTheLease,
            {assert_live_lease_blocks_reclaim.__name__},
            id="reaper-ignores-live-lease",
        ),
        pytest.param(
            _ReaperNeverReclaims,
            {
                assert_expired_lease_permits_reclaim.__name__,
                # With no reclaim, recovery cannot rotate the fence either.
                assert_fence_rotates_through_recovery.__name__,
                # The stale-token proofs cannot even set up their re-claim.
                assert_stale_token_is_rejected.__name__,
                assert_lease_renewal_is_fenced.__name__,
            },
            id="reaper-never-reclaims",
        ),
        pytest.param(
            _KeepsTokenThroughReclaim,
            {
                assert_stale_token_is_rejected.__name__,
                assert_lease_renewal_is_fenced.__name__,
            },
            id="reaped-owner-token-still-current",
        ),
        pytest.param(
            _ReleaseStrandsTheRow,
            {assert_release_returns_the_row_unspent.__name__},
            id="release-strands-the-row",
        ),
    ],
)
def test_each_broken_owner_fails_exactly_its_own_proofs(
    make_owner: Callable[[], _InMemoryOwner], expected_failures: set[str]
) -> None:
    assert _verdicts(make_owner) == expected_failures


def test_a_reaped_owner_cannot_touch_the_row_before_it_is_claimed_again() -> None:
    """
    Regression: once the reaper re-arms a dead owner's row, that owner's token is
    dead too, not only after the next claim. Before the fix its late write moved
    the READY row to RETRYABLE, where no claim and no reaper would reach it.
    """
    owner = _InMemoryOwner()
    row_id = owner.make_claimable()
    claimed = owner.claim()
    assert claimed is not None
    _, dead = claimed
    owner.expire_lease(row_id)
    assert owner.reclaim_stalled(row_id) == "REARMED"
    assert owner.renew_lease(row_id, dead) is False
    assert owner.fenced_write(row_id, dead) is False
    assert owner.fenced_retry(row_id, dead) is False
    assert owner.release_unchanged(row_id, dead) is False
    assert owner.observe(row_id) == ("READY", -1.0)
    assert owner.claim() is not None, "the re-armed row must still be claimable"


def test_a_do_nothing_owner_no_longer_passes_the_profile() -> None:
    """
    Regression pin for the measured degenerate in the module docstring.

    An owner whose fenced operations return ``None`` once passed every
    invariant, because ``None`` read as a refusal. It must fail the stale-token
    proofs now that only ``False`` (or raising) counts as refusing — and with
    ``observe`` it fails the acceptance proofs as well.
    """
    with_observe = _verdicts(_DoesNothing)
    assert with_observe == {
        assert_current_token_write_is_accepted.__name__,
        assert_current_token_renewal_is_accepted.__name__,
        assert_stale_token_is_rejected.__name__,
        assert_lease_renewal_is_fenced.__name__,
    }
    without_observe = _verdicts(_DoesNothing, observe=False)
    assert without_observe == {
        assert_stale_token_is_rejected.__name__,
        assert_lease_renewal_is_fenced.__name__,
    }


def test_observe_is_what_catches_a_liar() -> None:
    """
    The upgrade ``observe`` buys, measured rather than described.

    An owner that refuses stale tokens correctly but writes nothing on success
    passes the whole profile without ``observe`` and fails the two acceptance
    proofs with it. An owner that refuses correctly but has already written
    fails the two refusal proofs under ``observe``. Without it, the write proof
    still catches it: the refused write it made to a row the reaper had just
    re-armed strands that row, so it cannot be claimed again. The renewal it
    makes does not strand anything, so only ``observe`` sees that one.
    """
    liar = _ReportsSuccessWritesNothing
    assert _verdicts(liar, observe=False) == set()
    assert _verdicts(liar) == {
        assert_current_token_write_is_accepted.__name__,
        assert_current_token_renewal_is_accepted.__name__,
    }

    late_guard = _RefusesAfterWriting
    assert _verdicts(late_guard, observe=False) == {assert_stale_token_is_rejected.__name__}
    assert _verdicts(late_guard) == {
        assert_stale_token_is_rejected.__name__,
        assert_lease_renewal_is_fenced.__name__,
    }


def test_an_owner_without_release_declines_that_proof() -> None:
    """``release_unchanged=None`` is a decline, not a failure."""
    owner = _InMemoryOwner()
    binding = FencedOwnership(
        name="no-release owner",
        make_claimable=owner.make_claimable,
        claim=owner.claim,
        fenced_write=owner.fenced_write,
        renew_lease=owner.renew_lease,
        expire_lease=owner.expire_lease,
        reclaim_stalled=owner.reclaim_stalled,
        release_unchanged=None,
    )
    assert_release_returns_the_row_unspent(binding)


class _LockedClaims(_InMemoryOwner):
    """
    The conforming owner with an atomic claim, for the race proof.

    The dict-based claim above is check-then-set, which is exactly the shape
    the two-connection proof exists to catch — under two threads it can
    genuinely double-claim, nondeterministically. A lock is this owner's
    equivalent of the database's atomicity, and the nondeterministic failing
    direction is deliberately not asserted here: a test that fails only when a
    race happens to interleave is a flake, not a proof. Adopters run this proof
    against real row locking.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()

    def claim(self) -> tuple[int, UUID] | None:
        with self._lock:
            return super().claim()


def test_the_race_proof_passes_a_locked_claim() -> None:
    assert_claim_is_exclusive_across_connections(_binding(_LockedClaims()))


class _RendezvousClaims(_InMemoryOwner):
    """
    A non-atomic claim made deterministic: both racers read READY before either writes.

    The plain dict claim double-claims only when the threads happen to interleave,
    which would make a flaky test. Here each racer waits, between its read and its
    write, until the other has read too, so the double claim always happens.
    """

    def __init__(self) -> None:
        super().__init__()
        self._both_have_read = threading.Barrier(2, timeout=5)

    def claim(self) -> tuple[int, UUID] | None:
        for row_id, row in sorted(self.rows.items()):
            if row.state == "READY":
                self._both_have_read.wait()
                row.state = "CLAIMED"
                row.token = uuid4()
                row.lease_expires_at = self.clock + _LEASE_SECONDS
                return (row_id, row.token)
        return None


def test_the_race_proof_fails_a_claim_that_is_not_atomic() -> None:
    with pytest.raises(AssertionError, match="2 of 2 concurrent claims won"):
        assert_claim_is_exclusive_across_connections(_binding(_RendezvousClaims()))


class _HungClaims(_LockedClaims):
    """
    An atomic claim whose loser never comes back: it waits for a lock nothing releases.

    The winner returns, so counting only the racers that returned finds exactly one
    winner. Blocked on the other connection's uncommitted claim, the loser is what a
    deadlock or a stalled claim looks like.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self._first = threading.Lock()
        self._entered = False

    def claim(self) -> tuple[int, UUID] | None:
        with self._first:
            first, self._entered = not self._entered, True
        if not first:
            self.release.wait(timeout=30)
        return super().claim()


def test_the_race_proof_fails_when_a_racer_never_returns() -> None:
    owner = _HungClaims()
    try:
        with pytest.raises(
            AssertionError, match=r"claim-racer-\d had not returned 0\.3s after the race began .* blocked, not lost"
        ):
            assert_claim_is_exclusive_across_connections(_binding(owner), timeout=0.3)
    finally:
        owner.release.set()


def test_a_racer_that_raises_fails_the_race_proof_with_its_error() -> None:
    class _Raises(_LockedClaims):
        def claim(self) -> tuple[int, UUID] | None:
            raise RuntimeError("deadlock detected")

    with pytest.raises(AssertionError, match="raised instead of losing cleanly.*deadlock detected"):
        assert_claim_is_exclusive_across_connections(_binding(_Raises()))


def test_the_binding_guard_rejects_a_test_module_owner() -> None:
    """
    Profile B's counterfeit is this very file's reference owner: a dict machine
    that passes every behavioral proof while production does none of it. The
    binding guard accepts the root-owned reference (the composite above runs
    it) and must reject the same shape the moment it is authored in a test
    module — this class is a byte-for-byte re-implementation of the claim.
    """

    class _TestModuleOwner(_InMemoryOwner):
        def claim(self) -> tuple[int, UUID] | None:
            for row_id, row in sorted(self.rows.items()):
                if row.state == "READY":
                    row.state = "CLAIMED"
                    row.token = uuid4()
                    row.lease_expires_at = self.clock + _LEASE_SECONDS
                    return (row_id, row.token)
            return None

    with pytest.raises(AssertionError, match="claim.*references no production"):
        assert_ownership_bindings_are_production_bound(_binding(_TestModuleOwner()))


def test_the_binding_guard_rejects_an_orm_authored_fence() -> None:
    """A fenced write copied into the adapter as ORM code is authorship, not forwarding."""

    class _FakeManager(list):
        def filter(self, **kwargs) -> "_FakeManager":
            return self

        def update(self, **kwargs) -> int:
            return 1

    class _FakeModel:
        objects = _FakeManager()

    owner = _InMemoryOwner()
    binding = FencedOwnership(
        name="orm-authored owner",
        make_claimable=owner.make_claimable,
        claim=owner.claim,
        fenced_write=lambda row_id, token: bool(_FakeModel.objects.filter(pk=row_id, token=token).update(state="X")),
        renew_lease=owner.renew_lease,
        expire_lease=owner.expire_lease,
        reclaim_stalled=owner.reclaim_stalled,
    )
    with pytest.raises(AssertionError, match="fenced_write.*authors production semantics"):
        assert_ownership_transitions_are_production_bound(binding)


def test_the_lease_duration_proof_reads_the_configuration() -> None:
    from datetime import timedelta

    # Renewing during work discharges the duration requirement entirely.
    assert_the_lease_outlives_the_work(
        name="renewing worker",
        lease=timedelta(seconds=30),
        max_work_duration=timedelta(hours=1),
        renews_during_work=True,
    )
    # Without renewal the lease must exceed the worst-case run.
    with pytest.raises(AssertionError, match="never renewed"):
        assert_the_lease_outlives_the_work(
            name="non-renewing worker",
            lease=timedelta(seconds=30),
            max_work_duration=timedelta(hours=1),
            renews_during_work=False,
        )


def test_each_racer_knows_the_race_deadline_so_the_host_can_bound_its_waits() -> None:
    seen: list[float | None] = []

    class _Recording(_LockedClaims):
        def claim(self) -> tuple[int, UUID] | None:
            seen.append(race_timeout())
            return super().claim()

    assert_claim_is_exclusive_across_connections(_binding(_Recording()), timeout=3)
    assert seen == [3, 3]
    assert race_timeout() is None, "outside the race the calling thread is no racer"


def test_the_race_deadline_is_the_ownerships_own_setting() -> None:
    # The generated case calls the proof with no timeout: the deadline an adopter can raise is on the binding.
    seen: list[float | None] = []

    class _Recording(_LockedClaims):
        def claim(self) -> tuple[int, UUID] | None:
            seen.append(race_timeout())
            return super().claim()

    assert_claim_is_exclusive_across_connections(_binding(_Recording()).model_copy(update={"race_timeout": 4.0}))
    assert seen == [4.0, 4.0]


def test_a_racer_that_raises_is_told_which_setting_to_raise() -> None:
    class _Raises(_LockedClaims):
        def claim(self) -> tuple[int, UUID] | None:
            raise RuntimeError("canceling statement due to lock timeout")

    with pytest.raises(AssertionError, match=r"(?s)bounded at 1s, half the race's 2s.*FencedOwnership\.race_timeout"):
        assert_claim_is_exclusive_across_connections(_binding(_Raises()).model_copy(update={"race_timeout": 2.0}))


def test_a_race_timeout_that_is_not_positive_is_refused() -> None:
    with pytest.raises(ObligationContractDesignError, match="race_timeout"):
        _binding(_LockedClaims()).model_copy(update={"race_timeout": 0.0})


@pytest.mark.parametrize("timeout", [0.0, -1.0, 0.001, float("nan"), float("inf")])
@pytest.mark.parametrize("direct", [False, True], ids=["binding", "proof-argument"])
def test_a_race_deadline_cannot_disable_the_database_bounds(timeout: float, direct: bool) -> None:
    with pytest.raises(ObligationContractDesignError, match="timeout"):
        owner = _binding(_LockedClaims())
        if direct:
            assert_claim_is_exclusive_across_connections(owner, timeout=timeout)
        else:
            owner.model_copy(update={"race_timeout": timeout})


def test_the_waiting_thread_cleans_only_the_stalled_racer_before_failure() -> None:
    from contextlib import contextmanager

    from pytest_obligation.host import current_host, hosted

    owner = _HungClaims()
    actors: list[threading.Thread] = []
    cleaned: list[str] = []

    @contextmanager
    def scope() -> Iterator[Callable[[], None]]:
        actor = threading.current_thread()
        actors.append(actor)

        def cleanup() -> None:
            assert threading.current_thread() is threading.main_thread()
            cleaned.append(actor.name)
            owner.release.set()

        yield cleanup

    try:
        with hosted(current_host().model_copy(update={"connection_scope": scope})):
            with pytest.raises(AssertionError, match="had not returned"):
                assert_claim_is_exclusive_across_connections(_binding(owner), timeout=0.1)
        assert len(cleaned) == 1, "the successful racer must not be terminated"
    finally:
        owner.release.set()
        for actor in actors:
            actor.join(timeout=2)
            assert not actor.is_alive()


def test_a_connection_scope_setup_failure_is_reported_by_the_race() -> None:
    from contextlib import contextmanager

    from pytest_obligation.host import current_host, hosted

    @contextmanager
    def broken_scope() -> Iterator[None]:
        raise RuntimeError("cannot open the worker connection")
        yield  # pragma: no cover - gives the failing setup a context-manager boundary

    with hosted(current_host().model_copy(update={"connection_scope": broken_scope})):
        with pytest.raises(AssertionError, match="raised instead of losing cleanly.*cannot open the worker connection"):
            assert_claim_is_exclusive_across_connections(_binding(_LockedClaims()), timeout=0.1)


def test_claim_interleaver_deterministically_catches_check_then_act_and_accepts_atomic_claim() -> None:
    """Deterministic interleaving exposes non-atomic check-then-act claims without thread timing."""

    class _PausableCheckThenAct(_InMemoryOwner):
        def __init__(self) -> None:
            super().__init__()
            self.on_after_read: Callable[[], None] | None = None

        def claim(self) -> tuple[int, UUID] | None:
            for row_id, row in sorted(self.rows.items()):
                if row.state == "READY":
                    hook = self.on_after_read
                    self.on_after_read = None
                    if hook is not None:
                        hook()
                    row.state = "CLAIMED"
                    row.token = uuid4()
                    row.lease_expires_at = self.clock + _LEASE_SECONDS
                    return (row_id, row.token)
            return None

    buggy = _PausableCheckThenAct()

    def interleave_after_read(first: Callable[[], object], second: Callable[[], object]) -> tuple[object, object]:
        second_results: list[object] = []
        buggy.on_after_read = lambda: second_results.append(second())
        first_result = first()
        assert len(second_results) == 1
        return (first_result, second_results[0])

    with pytest.raises(AssertionError, match="2 of 2 concurrent claims won"):
        assert_claim_is_exclusive_across_connections(
            _binding(buggy).model_copy(update={"claim_interleaver": interleave_after_read})
        )

    # Atomic claim (returns None on second call) passes under the same interleaver contract.
    atomic = _LockedClaims()
    assert_claim_is_exclusive_across_connections(
        _binding(atomic).model_copy(update={"claim_interleaver": lambda first, second: (first(), second())})
    )


def test_claim_interleaver_reports_claim_errors_and_preserves_positive_control_assertions() -> None:
    def raises_runtime(_first: Callable[[], object], _second: Callable[[], object]) -> tuple[object, object]:
        raise RuntimeError("serialization failure")

    with pytest.raises(AssertionError, match="deterministically interleaved claim raised.*serialization failure"):
        assert_claim_is_exclusive_across_connections(
            _binding(_LockedClaims()).model_copy(update={"claim_interleaver": raises_runtime})
        )

    def fails_positive_control(_first: Callable[[], object], _second: Callable[[], object]) -> tuple[object, object]:
        raise AssertionError("positive control failed: SQL pattern unmatched")

    with pytest.raises(AssertionError, match="positive control failed: SQL pattern unmatched"):
        assert_claim_is_exclusive_across_connections(
            _binding(_LockedClaims()).model_copy(update={"claim_interleaver": fails_positive_control})
        )


def test_claim_interleaver_cannot_invent_a_losing_claim() -> None:
    binding = _binding(_LockedClaims()).model_copy(update={"claim_interleaver": lambda first, _second: (first(), None)})
    with pytest.raises(AssertionError, match="without running second claim"):
        assert_claim_is_exclusive_across_connections(binding)
