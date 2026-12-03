# pytest-obligation Roadmap

This roadmap tracks the highest-leverage improvements to `pytest-obligation` across four tracks: closing proof blind spots, cutting CI and test wall-clock latency, improving failure diagnostics and adoption ergonomics, and adding new conformance profiles.

Every item keeps the package's core rule: **a green result must never hide a real failure mode**, and every optimization or new capability must ship with negative controls proving it still rejects the defects it exists to catch.

---

## Track 1: Soundness & Coverage Blind Spots

### 1.1 Cross-worker lock order and targeted database contention tests
- **Gap**: [`LOCK_ORDER_LEDGER`](../package/src/pytest_obligation/integrations/django/lock_order.py) is process-local. Under `pytest -n auto`, opposing lock orders executed on different xdist workers are never compared. Regex SQL classification also misses `FOR SHARE`/`FOR KEY SHARE`, implicit foreign-key parent locks, `LOCK TABLE`, unquoted raw SQL, and row locks acquired inside triggers or database functions.
- **Direction**:
  - Persist recorded `LockSequence` entries through pytest/xdist worker output (matching how [`pytest_plugin.py`](../package/src/pytest_obligation/pytest_plugin.py) merges profile and history evidence) and validate the global lock-order graph once in `pytest_sessionfinish`.
  - For a known trigger or foreign-key path, coordinate two PostgreSQL sessions and test whether a specific row lock blocks the contender. Capture the blocking PID and lock snapshot for diagnosis. PostgreSQL normally stores row locks on disk, and a snapshot after a statement cannot establish the acquisition order inside it. [PostgreSQL lock visibility](https://www.postgresql.org/docs/18/view-pg-locks.html)
- **Verification**: Real multi-worker xdist test catching opposing lock orders split across workers, and a separate two-session test that distinguishes opposite acquisition orders on a named trigger or foreign-key path.

### 1.2 Multi-connection and multi-thread commit visibility
- **Gap**: [`django_worker_killer`](../package/src/pytest_obligation/integrations/django/commits.py) and [`interrupt_after_statement`](../package/src/pytest_obligation/integrations/django/admission.py) only instrument `connections["default"]` on the calling thread. Commits on secondary database aliases, worker threads, or async pools are neither counted nor interrupted.
- **Direction**:
  - Allow instrumenting all configured writable aliases (or an explicit `aliases=` set) in `django_worker_killer` and `interrupt_after_statement`.
  - Detect and either count or fail on unobserved cross-alias / cross-thread commits during a transition.
- **Verification**: Real multi-alias / multi-thread transition tests proving split-connection handoffs are caught as crash boundaries.

### 1.3 Crash-during-recovery (depth-1 double-fault histories)
- **Gap**: [`crash_histories`](../package/src/pytest_obligation/crash_histories.py) only kills the initial transition, never the recovery worker itself. Multi-step recovery sweeps (claim → external call → settle → schedule next step) can strand or duplicate work when killed mid-recovery.
- **Direction**:
  - Add an opt-in `crash_recovery=True` mode that injects commit and external-call deaths during the first recovery pass and verifies convergence after a second recovery pass.
- **Verification**: Conforming recovery passes; deliberately non-idempotent or split-commit recovery fails.

### 1.4 Stored-procedure `CALL` commit observation
- **Gap**: [`execute_reporting_autocommit_write`](../package/src/pytest_obligation/integrations/django/writes.py) cannot wrap `CALL` in a single-statement transaction because procedures may issue `COMMIT` internally (tracked as an xfail in [`test_commit_observer.py`](../package/tests/django/test_commit_observer.py)).
- **Direction**:
  - Detect procedure writes without wrapping in a transaction block (for example via PostgreSQL snapshot xid progression or table write-counter deltas on isolated test databases, or conservative counting with an explicit read-only opt-out) and remove the xfail.
- **Verification**: Writing `CALL` increments the commit count and becomes a crash boundary; read-only `CALL` does not over-trigger where detectable.

### 1.5 Static handoff scanner expansion
- **Gap**: [`coverage/sites.py`](../package/src/pytest_obligation/coverage/sites.py) misses fire-and-forget in-process concurrency (`asyncio.create_task`, `ThreadPoolExecutor.submit`, `threading.Thread.start`), Celery class-based `Task` subclasses, and Dramatiq `group`/`pipeline`.
- **Direction**:
  - Add an opt-in `in-process-async` site kind to flag fire-and-forget background tasks that vanish on pod shutdown/SIGKILL.
  - Extend static resolution to Celery class-based tasks and Dramatiq pipelines/groups.
- **Verification**: Static scan unit tests covering both positive detection and false-positive resistance.

---

## Track 2: Speed & CI Critical Path (Target: ~8m → ~2–3m)

Measured baseline from CI run `47103508806` (post-#242):
- `redis` lane: **8m 09s** (CI critical path — `TestCeleryWorkerContract` 86s, `TestWorkerSetup` 76s, `check_celery_regressions.py` 2m 18s, `examples/rq_tutorial` 72s)
- `saleor` lane: **4m 34s** (single-worker; two single tests take 34s each)
- `demos` lane: **4m 09s**

### 2.1 Cut Celery `worker_history` and Redis lane wall-clock time
- **Bottleneck**: [`worker_history`](../package/src/pytest_obligation/integrations/celery_worker.py) spawns two full `celery worker` subprocesses per history (`run` + `recover`), each sleeping `IDLE_FOR=1.0s` + `quiet=1.0s` and waiting for warm `SIGTERM` shutdown — 14 worker cold-starts and ~28s of fixed sleeps per test. `examples/rq_tutorial` runs serially without xdist.
- **Direction**:
  - Skip spawning a second recovery worker when a `normal` run (or already-settled non-fault path) has no pending work, and avoid redundant idle/quiet sleeps when a custom `settled` predicate or broker/result check proves quiescence.
  - Run independent `ProcessHistory` fault points concurrently (using isolated hostnames/queues/scratch dirs) or shrink fixed wait overheads in `running_worker` / `_idle` without weakening fault observation.
  - Parallelize `examples/rq_tutorial` with `pytest-xdist` (`-n`) and trim unnecessary subprocess overhead in [`scripts/check_celery_regressions.py`](../scripts/check_celery_regressions.py).
- **Verification**: Preserve every fault injection, negative control, and Celery upstream regression check (`#10752` and `#10759`) while measurably cutting `redis` CI lane time.

### 2.2 Extend psycopg 3 pipeline batching to autocommit DML
- **Bottleneck**: [`execute_reporting_autocommit_write`](../package/src/pytest_obligation/integrations/django/writes.py) batches autocommit `SELECT` via `database.pipeline()` (1 RTT instead of 4), while autocommit `INSERT`/`UPDATE`/`DELETE`/`MERGE`/`WITH` still pay 4 serial RTTs (`BEGIN`, statement, `pg_current_xact_id_if_assigned()`, `COMMIT`).
- **Direction**:
  - Extend the psycopg 3 `database.pipeline()` fast path to single-statement autocommit DML (`_TRANSACTIONAL_STATEMENTS`) with the exact same guards (non-`many`, single statement, no server-side cursor, single execute wrapper, explicit `ROLLBACK` on error).
- **Verification**: Full Django + psycopg2 + psycopg3 test suites, verifying `cursor.rowcount`, `cursor.statusmessage`, zero-row function writes, and `WorkerDied` crash boundaries remain identical.

### 2.3 Parallelize Saleor and heavy demo/crash-history suites
- **Bottleneck**: `demos/saleor_checkout` runs serially (~3m 21s test time), with single `HandoffHistory` cases taking 34s.
- **Direction**:
  - Enable `pytest-xdist` parallelism in `saleor` CI (with isolated worker databases) and evaluate splitting heavy demo suites or deduplicating redundant clean/probe runs in [`crash_histories.py`](../package/src/pytest_obligation/crash_histories.py) without weakening the repeatability control.
- **Verification**: Identical executed contract counts, xfail outcomes, and `check_adoption_cases.py` verification in CI.

---

## Track 3: Developer Experience, Diagnostics & Ecosystem

### 3.1 Commit provenance in `HistoriesDiverged` failures
- **Pain point**: A failure stating `"worker died after commit 4"` forces adopters to manually trace which SQL statement or ORM call was commit #4.
- **Direction**:
  - Record lightweight provenance per commit inside [`CommitWorker`](../package/src/pytest_obligation/worker_death.py) and [`django_worker_killer`](../package/src/pytest_obligation/integrations/django/commits.py) (e.g., last SQL command + target table + innermost production frame).
  - Include provenance in `HistoriesDiverged` failure diagnostics (while keeping findings-table keys stable, e.g. `"worker died after commit 4"`, so pinned `Findings` never break).
- **Verification**: Unit and Django tests asserting failure messages name the commit's SQL/call site while findings matching remains exact.

### 3.2 Contract scaffolding CLI (`pytest-obligation scaffold`)
- **Pain point**: First-time domain adoption requires writing substantial boilerplate across all 10 profile dispositions and `# ARRANGE` / `# REAL PRODUCTION` / `# EXTERNAL SEAM` / `# OBSERVE` annotations.
- **Direction**:
  - Add a CLI subcommand fed by [`coverage.scan`](../package/src/pytest_obligation/coverage/scan.py) that generates a starter `ObligationContract` module populated with discovered `DueWorkSource(...)` entries and `NotAssessed` placeholders.
- **Verification**: Generated skeleton collects cleanly under pytest and passes `due-work-harness check` once filled.

### 3.3 Framework-neutral PostgreSQL host (SQLAlchemy / FastAPI / raw psycopg 3)
- **Pain point**: [`postgres_plans.py`](../package/src/pytest_obligation/integrations/postgres_plans.py) is already framework-free, while commit killing, lock-order recording, MVCC probes, index checks, and database faults live under `integrations/django/`.
- **Direction**:
  - Factor the raw psycopg 3 primitives out of `integrations/django/` into a shared PostgreSQL host module and expose a thin SQLAlchemy / psycopg 3 adapter.
- **Verification**: Framework-free core check stays clean; new psycopg 3 / SQLAlchemy integration suite passes against PostgreSQL.

---

## Track 4: New Conformance Profiles

As documented in [What a green result means](../package/docs/what-a-green-result-means.md#known-gaps-in-coverage):

### 4.1 Deterministic-identity convergence profile
- **Need**: Domains that converge via deterministic external IDs or revision-keyed idempotency keys (e.g. Stripe idempotency keys, revision-keyed object storage writes) do not fit Profile E's stale-write rejection model cleanly.
- **Direction**: Define a profile verifying deterministic key derivation across retries, separation across distinct revisions, and single visible effect per logical revision.

### 4.2 Multi-step durable workflow / step-memoization profile
- **Need**: Multi-step workflows and sagas (DBOS, Prefect, Django/Celery chains) require that already-completed steps do not re-execute after a crash and that terminal failure either rolls forward or compensates consistently.
- **Direction**: Model step checkpoints, memoized replay, and compensation invariants as a dedicated profile backed by real workflow adopters.

### 4.3 Deterministic two-connection interleaving hooks in Profiles B and E
- **Need**: [`assert_claim_is_exclusive_across_connections`](../package/src/pytest_obligation/profiles/bounded_ownership.py) currently races two connections on a barrier rather than pausing at chosen SQL boundaries.
- **Direction**: Integrate the statement-pause machinery from [`mvcc_probes.py`](../package/src/pytest_obligation/integrations/django/mvcc_probes.py) into opt-in Profile B and E race proofs so TOCTOU and lost-update windows are exercised deterministically.

---

## Suggested Execution Order

1. **Track 2 (Speed & CI Critical Path)** — Immediate multiplier on every subsequent PR (`8m → 2–3m` feedback loop).
2. **Track 3.1 (Commit provenance in `HistoriesDiverged`)** — Small surface area, high daily debugging payoff.
3. **Track 1.1 & 1.2 (Cross-xdist lock order and targeted contention tests, multi-connection commit visibility)** — Closes the two highest-risk silent false negatives in real Django/PostgreSQL suites.
4. **Track 1.3–1.5, 3.2–3.3, and Track 4** — Incremental hardening, ergonomics, and new profile coverage.
