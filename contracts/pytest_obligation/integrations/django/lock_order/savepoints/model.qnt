// The recorder's visible ordering for two tables with one lockable row each.
// The model saves sets of held locks. The production implementation saves offsets
// in its acquisition history. A rollback can change only future ordering evidence.
module savepoint_lock_order {
  type Mark = { name: str, held: Set[str] }
  type View = { aBeforeB: bool, bBeforeA: bool }
  var held: Set[str]
  var marks: List[Mark]
  var observed: View
  var event: { op: str, arg: str }

  action init = all {
    held' = Set(), marks' = [], observed' = { aBeforeB: false, bBeforeA: false },
    event' = { op: "init", arg: "" }
  }

  action lockRow(arg: str): bool = all {
    held' = held.union(Set(arg)), marks' = marks,
    observed' = {
      aBeforeB: observed.aBeforeB or (arg == "b" and held.contains("a") and not(held.contains("b"))),
      bBeforeA: observed.bBeforeA or (arg == "a" and held.contains("b") and not(held.contains("a")))
    },
    event' = { op: "lockRow", arg: arg }
  }

  action save(arg: str): bool = all {
    marks.length() < 2, marks' = marks.append({ name: arg, held: held }),
    held' = held, observed' = observed, event' = { op: "save", arg: arg }
  }

  // A repeated name hides the older mark until the newer one is released.
  pure def latest(stack: List[Mark], name: str): int =
    stack.indices().filter(i => stack[i].name == name).fold(-1, (hi, i) => if (hi > i) hi else i)

  action rollbackTo(arg: str): bool = {
    val i = latest(marks, arg)
    all {
      i >= 0, held' = marks[i].held, marks' = marks.slice(0, i + 1),
      observed' = observed, event' = { op: "rollbackTo", arg: arg }
    }
  }

  action release(arg: str): bool = {
    val i = latest(marks, arg)
    all {
      i >= 0, held' = held, marks' = marks.slice(0, i),
      observed' = observed, event' = { op: "release", arg: arg }
    }
  }

  action step = {
    nondet name = Set("s", "t").oneOf()
    nondet table = Set("a", "b").oneOf()
    any { lockRow(table), save(name), rollbackTo(name), release(name) }
  }

  val contract = marks.length() <= 2 and
    (held.size() == 2 implies (observed.aBeforeB or observed.bBeforeA))

  action inspect = all {
    held' = held, marks' = marks, observed' = observed, event' = { op: "inspect", arg: "" }
  }

  run releaseRetainsLockTest = init.then(save("s")).then(lockRow("a")).then(release("s"))
    .then(lockRow("b")).then(lockRow("a"))
    .then(all { assert(observed.aBeforeB and not(observed.bBeforeA)), inspect })
  run rollbackReversesOrderTest = init.then(save("s")).then(lockRow("a")).then(rollbackTo("s"))
    .then(lockRow("b")).then(lockRow("a"))
    .then(all { assert(observed.bBeforeA and not(observed.aBeforeB)), inspect })
  run rollbackKeepsEvidenceTest = init.then(save("s")).then(lockRow("a")).then(lockRow("b")).then(rollbackTo("s"))
    .then(lockRow("b")).then(lockRow("a"))
    .then(all { assert(observed.aBeforeB and observed.bBeforeA), inspect })
  // The inner rollback keeps A. Release exposes the older mark, whose rollback releases A.
  run shadowedNameTest = init.then(save("s")).then(lockRow("a")).then(save("s")).then(rollbackTo("s"))
    .then(lockRow("b")).then(release("s")).then(rollbackTo("s")).then(rollbackTo("s"))
    .then(lockRow("b")).then(lockRow("a"))
    .then(all { assert(observed.aBeforeB and observed.bBeforeA), inspect })
  run rollbackOuterTest = init.then(save("s")).then(lockRow("a")).then(save("t")).then(rollbackTo("s"))
    .then(lockRow("b")).then(lockRow("a"))
    .then(all { assert(observed.bBeforeA and not(observed.aBeforeB)), inspect })
}
