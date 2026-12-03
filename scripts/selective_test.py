"""Run only the tests affected by local edits, using CI-esta's lane graph and pytest-selective.

Plans affected test files against a Git base (default ``HEAD``) plus the live
working tree, caching the parsed import graph in ``.git/pytest-selective/`` so
repeat runs plan in ~1–3 seconds, then runs pytest with xdist work-stealing.

Examples:
    uv run --no-sync python scripts/selective_test.py
    uv run --no-sync python scripts/selective_test.py --base origin/main --lane django
    uv run --no-sync python scripts/selective_test.py --dry-run
    uv run --no-sync python scripts/selective_test.py --lane core -- -k writes
"""

import argparse
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LANE_FILE = ".github/test-lanes.json"

#: Local lanes this runner knows how to invoke, with their default pytest flags.
LANE_DEFAULTS: dict[str, tuple[str, ...]] = {
    "core": ("-n", "auto", "--dist", "worksteal"),
    "django": ("--ds=tests.django.settings", "-n", "4", "--dist", "worksteal"),
}


def _selector_requirement() -> str:
    return subprocess.check_output(
        [sys.executable, str(ROOT / "scripts/ci/selector_requirement.py")], cwd=ROOT, text=True
    ).strip()


def _plan_in_selector_env(base: str, lanes: list[str], *, working_tree: bool) -> dict[str, dict[str, Any]]:
    """Compute affected test files per lane using CI-esta and pytest-selective."""
    lane_inference = importlib.import_module("ci_esta.testing.lane_inference")
    impact_graph = importlib.import_module("pytest_selective.impact_graph")
    impact_selection = importlib.import_module("pytest_selective.impact_selection")
    wt = importlib.import_module("pytest_selective.working_tree")

    head = wt.snapshot_working_tree(ROOT) if working_tree else "HEAD"
    resolved = lane_inference.resolve(ROOT, base, head, ROOT / LANE_FILE)
    cache_rel = impact_graph.git(ROOT, "rev-parse", "--git-path", "pytest-selective/cache.sqlite3").decode().strip()
    cache = impact_graph.GraphCache(ROOT / cache_rel)

    plans: dict[str, dict[str, Any]] = {}
    for lane_name in lanes:
        lane = resolved.config.lanes.get(lane_name)
        if lane is None or not lane.roots:
            raise ValueError(f"Unknown or unrooted lane: {lane_name!r}")
        lane_config = resolved.config.graph.model_copy(update={"test_roots": lane.roots})
        report = impact_selection.affected(
            ROOT,
            base,
            head,
            lane_config,
            cache,
            dependency_token=os.environ.get("IMPACT_DEPENDENCY_TOKEN") or None,
        )
        plans[lane_name] = {
            "mode": report.mode,
            "total_files": report.total_files,
            "selected": list(lane.roots) if report.mode == "full" else list(report.selected),
            "roots": list(lane.roots),
        }
    return plans


def _plan(base: str, lanes: list[str], *, working_tree: bool) -> dict[str, dict[str, Any]]:
    """Run the planner, hopping into a cached uv selector environment if needed."""
    try:
        return _plan_in_selector_env(base, lanes, working_tree=working_tree)
    except ModuleNotFoundError:
        pass
    cmd = [
        "uv",
        "run",
        "--no-project",
        "--with",
        _selector_requirement(),
        "python",
        str(Path(__file__).resolve()),
        "--_plan-json",
        "--base",
        base,
        *(["--no-working-tree"] if not working_tree else []),
        *[arg for lane in lanes for arg in ("--lane", lane)],
    ]
    completed = subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True)
    return json.loads(completed.stdout)


def _pytest_command(lane: str, targets: list[str], extra_args: list[str], *, full: bool) -> list[str]:
    defaults = LANE_DEFAULTS.get(lane, ())
    if not full and len(targets) <= 2:
        # Spawning xdist workers costs ~2-3s, which is slower than running 1-2 files inline.
        filtered: list[str] = []
        skip_next = False
        for flag in defaults:
            if skip_next:
                skip_next = False
                continue
            if flag in ("-n", "--dist"):
                skip_next = True
                continue
            filtered.append(flag)
        defaults = tuple(filtered)
    cmd = ["uv", "run", "--no-sync", "pytest", *targets, *defaults, *extra_args]
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--lane",
        action="append",
        choices=sorted(LANE_DEFAULTS),
        help="Lane(s) to plan and run (default: core, plus django when PGDATABASE is set).",
    )
    parser.add_argument("--base", default="HEAD", help="Git ref to diff against (default: HEAD).")
    parser.add_argument("--no-working-tree", action="store_true", help="Diff base..HEAD only, ignoring local edits.")
    parser.add_argument(
        "--full", action="store_true", help="Bypass selection and run every file in the chosen lane(s)."
    )
    parser.add_argument("--dry-run", action="store_true", help="Print the planned commands without running pytest.")
    parser.add_argument("--_plan-json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER, help="Extra arguments passed to pytest after --.")
    args = parser.parse_args(argv)

    lanes = args.lane or (["core", "django"] if os.environ.get("PGDATABASE") else ["core"])
    if args._plan_json:
        print(json.dumps(_plan_in_selector_env(args.base, lanes, working_tree=not args.no_working_tree)))
        return 0

    extra_args = list(args.pytest_args)
    if extra_args and extra_args[0] == "--":
        extra_args = extra_args[1:]

    started = time.perf_counter()
    plans = _plan(args.base, lanes, working_tree=not args.no_working_tree)
    elapsed = time.perf_counter() - started
    if args.full:
        for lane in lanes:
            plans[lane]["mode"] = "full"
            plans[lane]["selected"] = plans[lane]["roots"]
    else:
        print(f"Planned {', '.join(lanes)} in {elapsed:.2f}s (base={args.base})", flush=True)

    exit_code = 0
    for lane in lanes:
        plan = plans[lane]
        selected: list[str] = list(plan["selected"])
        if not selected:
            print(f"[{lane}] 0 of {plan['total_files']} test files affected; skipped.", flush=True)
            continue
        label = "full lane" if plan["mode"] == "full" else f"{len(selected)} of {plan['total_files']} test files"
        cmd = _pytest_command(lane, selected, extra_args, full=plan["mode"] == "full")
        print(f"[{lane}] Running {label}: {' '.join(cmd)}", flush=True)
        if args.dry_run:
            continue
        result = subprocess.run(cmd, cwd=ROOT)
        if result.returncode != 0:
            exit_code = result.returncode
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
