---
title: Verification is all you need
description: How pytest-obligation's adversarial behavioral contracts and two-way statement-cost ratchets let AI agents rewrite hot-path SQL in django-due until it beat Procrastinate 9.1-9.8x and hand-tuned native bulk code 5/5 without breaking a single guarantee.
---

# Verification Is All You Need

*How adversarial obligation contracts and two-way statement-cost ratchets turned AI optimization into bare-metal speed without sacrificing a single durability guarantee.*

Eight years after *"Attention Is All You Need"* drove the marginal cost of generating code toward zero, engineering teams face a recurring paradox: **AI made typing 10× faster, yet teams still move nervously around the parts of their codebase that actually matter.** Billing pipelines, background job orchestrators, high-throughput database queries, stateful migrations.

They move nervously for a rational reason: **generation outran verification.**

In a human-only world, writing code was slow enough that informal safety nets—code review, happy-path unit tests, institutional memory—barely kept pace. When an AI agent can produce ten plausible rewrites before lunch, informal review collapses. A diff can look idiomatic, pass every mocked unit test, shave four SQL queries off a hot path, and still hide a lock-order deadlock or silent double-send bug that only fires under production contention.

What turns abundant generation into safe, extraordinary engineering is **the executable cage you put around it.** Across more than 25 surgical performance PRs on [`django-due`](https://github.com/gigaverse-app/due), `pytest-obligation`, and Gigaverse's production backend, we watched three executable oracles turn a safe, generic framework into the fastest option in production—**beating Procrastinate 3.10 by 9.1–9.8× and beating Gigaverse's own hand-tuned native bulk email engine 5 out of 5 scenarios.**

---

## 1. The Three Oracles Behind Safe AI Optimization

"Write more unit tests" is not enough. Mocked databases, mocked brokers, and sequential happy paths let optimizing agents slip through like water through a fishing net. Safe, aggressive optimization requires **three executable oracles** operating as a closed loop:

![Four-stage closed-loop engineering workflow showing AI tuning, pytest-obligation safety and crash proofs, the two-way statement-cost ratchet, and empirical benchmark gates](../documentation/assets/verification-ratchet.svg)

1. **Adversarial Behavioral Contracts (`pytest-obligation` A–J profiles):** Real crashes (`SIGKILL`), lost notifications, lease expiries, lock contention, `BEFORE UPDATE` triggers, and Hypothesis schedule/input shrinking against real PostgreSQL—not mocked calls. See [How the proofs work](../package/docs/how-it-works.md) and [Interleavings and replay](../package/docs/interleavings.md).
2. **Two-Way Resource Ratchets (`obligation_cost_baseline.yaml`):** Exact SQL statement shapes pinned in version control for `idle tick`, `per owed row`, and `one delivery`—failing CI in **both** directions: **+1 statement** fails red as a regression, and **−1 statement** *also* fails red (*"sends less than recorded — keep the saving"*) until the lower floor is committed. See [Hold database round trips to a baseline](../package/docs/cost-contracts.md).
3. **Empirical Reality Gates (ABBA Benchmarks + Discipline to Revert):** Paired interleaved wall time, `p50`/`p95`, CPU microseconds, commits, and WAL bytes on real infrastructure—paired with the rule that any "clever" diff that does not move real numbers gets reverted, even when every safety test passes.

---

## 2. Case Study: `django-due` + `pytest-obligation`

Early `django-due` (`0.14.1`) prioritized clean, isolated durability boundaries. Every safety check lived behind its own explicit transaction and Django ORM call: **5 server commits, 4 explicit `BEGIN`/`COMMIT` blocks, 4 row locks, 2 standalone `SELECT clock_timestamp()` round trips, 20 SQL lines in the cost contract, and 537 µs/member of Python/Pydantic CPU** per bulk chunk.

Even after an initial optimization pass (`0.14.2`), Due still trailed Gigaverse's hand-tuned, task-specific native bulk email engine by **+19.6% to +31.6%** in wall time.

Inside the three-oracle cage, AI agents collapsed every non-essential boundary across [PR #218](https://github.com/gigaverse-app/due/pull/218), [PR #221](https://github.com/gigaverse-app/due/pull/221), and [PR #223](https://github.com/gigaverse-app/due/pull/223) (`django-due==0.14.3`)—folding clocks into PostgreSQL, replacing repetitive ORM compilation with `psycopg3`-prepared static SQL templates, stripping Pydantic deep copies, and fusing inline bulk delivery into **2 server commits and 3 SQL statements** (`Phase A` pre-I/O + `Phase B` single autocommit CTE with strict `work → attempt` lock order and `repair_pending = NOT EXISTS (SELECT 1 FROM settled)`).

For the full SQL templates, lock-order design, and benchmark charts, see Due's companion guide: [Performance engineering in Due](https://due.readthedocs.io/en/latest/docs/performance-engineering/).

### Measured Outcomes on Real PostgreSQL

| Benchmark | Baseline | After (`django-due 0.14.2–0.14.3`) | Outcome |
| --- | ---: | ---: | ---: |
| **Matched 20-book 2-stage workflow vs Procrastinate `3.10`** *(identical 11-case real-process crash matrix)* | `2,897.5 ms` | **`295.6–318.4 ms`** | **9.1–9.8× faster** |
| **Bulk throughput (`measure_execution.py`, 1 worker)** | `87.8 jobs/s` (`537 µs/member`) | **`190.1 jobs/s`** (`130 µs/member`) | **2.17× throughput · 4.13× lower CPU** |
| **Bulk throughput (`measure_execution.py`, 8 workers)** | `188.3 jobs/s` (`p50 38.5 ms`) | **`720.1 jobs/s`** (`p50 10.5 ms`) | **3.82× throughput** |
| **9-chunk × 50-item inline bulk wall time** | `182.27 ms` (`99` SQL / `171` RTTs) | **`54.72 ms`** ordinary / **`43.68 ms`** batch=4 | **3.33× / 4.17× faster** |
| **Due `0.14.3` vs hand-tuned native bulk email (5/5 scenarios)** | `45.8–94.6 ms` | **`39.5–83.2 ms`** | **−7.8% to −33.9% wall time (5/5 wins)** |
| **Marginal per-50-recipient-chunk cost vs native** | `11.0 SQL · 3.0 commits · 16.28 ms` | **`6.0 SQL · 1.0 commit · 14.57 ms`** | **−45.5% SQL · −66.7% commits · +0.8% WAL parity** |

---

## 3. How Every Oracle Earned Its Keep

Aggressive SQL rewriting is notoriously hazardous. We could ship these changes rapidly not because we trusted the optimizing agent, but because **every single oracle actively caught real hazards**:

### 3.1 Adversarial Contracts Caught 15 Subtle Parity Defects ([`due` PR #222](https://github.com/gigaverse-app/due/pull/222))

Due's own conformance report executes **1,132 generated `pytest-obligation` checks across 17 applications** against real PostgreSQL with zero failures and zero coverage gaps.

When adversarial reviews of the fast SQL rewrites (`#218` and `#221`) uncovered **15 subtle parity findings**, we did not just patch them—PR `#222` turned **all 15 into permanent executable contracts** and replayed them against the historical commits to prove every single defect failed CI red:

- Contended claims waiting on a row lock observing an `UNKNOWN` attempt committed by the prior lock holder under real PostgreSQL `READ COMMITTED` snapshots
- Primary write-routing enforcement (`RejectReplicaRead`) across every static SQL fast path
- `BEFORE UPDATE` database triggers returning `NULL` during fused Phase B settlement—proving `repair_pending = NOT EXISTS (SELECT 1 FROM settled)` preserves the receipt even when the work-row update is suppressed
- Real child-process `SIGKILL` death *inside* the application's `progress_updates` callback, verifying the durable receipt survives and recovery finishes with exactly one external provider call
- Custom Pydantic `model_post_init` hooks and Django 6.1 `fetch_mode` / custom model loaders falling back cleanly to the ORM
- A seeded retry-ordering mutation that escaped a two-recipient fixture, which Hypothesis immediately shrank to a minimal 3-recipient counterexample (`a, z, A`)

Every review catch permanently expanded the cage. Neither a human nor an AI agent can re-introduce those 15 classes of defect.

### 3.2 The Two-Way Statement-Cost Ratchet Compounded Savings Downstream ([`due` PR #183](https://github.com/gigaverse-app/due/pull/183))

`pytest-obligation`'s cost contracts tracked `composed_inline_chunk_self_test: one delivery` down across commits:

| Commit / PR | `begin` / `commit` | Row locks | Clock selects | DML (`insert` + `update`) | Total baseline lines |
| --- | ---: | ---: | ---: | ---: | ---: |
| `8d4d100` (`#183`, `0.14.0`) | 4 / 4 | 4 | 2 | 6 | **20** |
| `060b4e4` (`#218`, static SQL) | 2 / 2 | 1 | 0 | 5 | **10** |
| `58204e5` (`#221`, Phase A + B) | 2 / 2 | 1 | 0 | 4 | **9** *(3 SQL / 2 commits on fused path)* |

Then came the compounding payoff: when Gigaverse's production backend upgraded from `django-due==0.14.2` to `0.14.3`, its `test_statement_cost` suite immediately failed **80 existing obligation contracts** across completely unrelated domains—account purges, community renditions, feed projections, media teardowns, recording starts—with *"sends less than recorded — keep the saving"* and **zero regressions**.

One contract-guarded optimization in the core primitive automatically made 80 downstream workflows faster and locked the lower floor into CI forever.

### 3.3 The Empirical Reality Gate Reverted a Clever Non-Improvement ([`due` PR #163](https://github.com/gigaverse-app/due/pull/163) → [`#167`](https://github.com/gigaverse-app/due/pull/167))

Static SQL counts are necessary, not sufficient. In PR `#163`, an opt-in mode fused claim + application preparation + initial `UNKNOWN` attempt into a single transaction. It removed **4 SQL statements, 2 writes, and 2 commits**, and passed all **879** safety and conformance tests.

Then the paired benchmark ran on the two-chunk mail workload: **`47.74 ms` median before vs `48.34 ms` after.** Holding row locks across application preparation widened lock scope and added API complexity for zero wall-time gain. In PR `#167`, we reverted it completely.

---

## 4. Applying This Pattern to Your Own Codebase

You do not need `django-due` to use this methodology—`pytest-obligation` works with plain Python callables, Django, Celery, RQ, Kafka, MongoDB, Prefect, or custom workers:

1. **Enroll the real boundary before optimizing:** Bind an `ObligationContract` to your real database, recovery loop, and observable product state ([Quickstart](../package/docs/adopting.md)), and verify with [negative controls](../package/docs/false-greens.md) that breaking recovery turns the suite red.
2. **Pin statement-cost baselines in both directions:** Add [cost contracts](../package/docs/cost-contracts.md) to hot paths so neither humans nor AI agents can smuggle extra queries in—or let a hard-won saving silently rot later.
3. **Turn every review finding into a permanent check:** When code review spots a race, trigger interaction, or edge case, encode the reproducer in CI before merging the fix.
4. **Gate merges on real measurements:** Keep changes that move real wall time, CPU, or database load on paired runs; revert changes that only look clever on paper.

When code generation becomes abundant, **executable verification is the real engineering moat.**
