# Savepoints and row-lock order

The lock recorder reports an edge when a transaction acquires a row lock while it already holds the other table’s row lock. Rolling back to a savepoint restores the earlier set of locks. An edge witnessed before that rollback remains evidence. Releasing a savepoint preserves its locks.

| History | Observed edges |
| --- | --- |
| Save, lock A, release, lock B, lock A | A→B |
| Save, lock A, roll back, lock B, lock A | B→A |
| Save, lock A, lock B, roll back, lock B, lock A | A→B and B→A |

The [model](model.qnt) tracks held locks, snapshots at named savepoints, and the two witnessed directions. The [driver](conftest.py) translates actions into PostgreSQL statements against two temporary tables, each containing one row. After each step it replays the prefix in a fresh transaction and reads the completed report from the public recorder. The separate [two-session NOWAIT test](../../../../../../package/tests/django/test_lock_order.py) checks when PostgreSQL releases the actual locks.

The bounds are two names, depth two, and ten steps per sampled history. Witnesses include reuse of a shadowed name, repeated rollback to the same target, and rollback past an inner savepoint. Both directions use ordinary blocking row locks. Deadlock scheduling, multi-row locking statements and SQL parsing are outside this model.

The [pre-fix recorder](history/recorder-1e88901.py.txt) reproduces the inversion discovered during review of #242 and fixed in #245. A second mutant restores held locks but drops historical edges on rollback. Both must produce an observable mismatch.

Run from the repository root with the usual Django test PostgreSQL settings:

```sh
uv run --no-sync pytest -c contracts/quint.ini contracts/pytest_obligation/integrations/django/lock_order/savepoints
```
