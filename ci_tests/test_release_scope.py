"""Prove Release Please scope classification, native gate waiver, and fail-closed invariants."""

# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/release.yml
# gv:test-dependency: .github/workflows/package.yml
# gv:test-dependency: release-please-config.json

import json
import unittest
from pathlib import Path

import yaml
from ci_esta.testing.workflow_policy import (
    assert_no_cancel_immune_jobs,
    assert_no_implicit_success_on_skipped_ancestors,
    assert_release_scope_wiring,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github/workflows"
CI_WORKFLOW = WORKFLOWS_DIR / "ci.yml"
RELEASE_WORKFLOW = WORKFLOWS_DIR / "release.yml"
PACKAGE_WORKFLOW = WORKFLOWS_DIR / "package.yml"
RELEASE_PLEASE_CONFIG = ROOT / "release-please-config.json"

CI_ESTA_PINNED_SHA = "86e758f844aca4e59820647fc6dda106f7b3dd53"
RELEASE_SCOPE_ACTION = f"gigaverse-app/ci-esta/actions/release-scope@{CI_ESTA_PINNED_SHA}"
PLAN_WORK_ACTION = f"gigaverse-app/ci-esta/actions/plan-work@{CI_ESTA_PINNED_SHA}"
VALIDATION_GATE_ACTION = f"gigaverse-app/ci-esta/actions/validation-gate@{CI_ESTA_PINNED_SHA}"

MANDATORY_ON_RELEASE_JOBS = frozenset({"select-tests", "lint", "ci-contracts", "build"})
OVERRIDE_LABEL = "test:full"


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class ReleaseScopeContractTests(unittest.TestCase):
    def test_ci_esta_workflow_policy_invariants_hold(self):
        """INVARIANT: release-scope permissions/checkout, skipped-ancestor guards, and cancellation hold."""
        assert_release_scope_wiring(WORKFLOWS_DIR)
        assert_no_implicit_success_on_skipped_ancestors(WORKFLOWS_DIR)
        assert_no_cancel_immune_jobs(WORKFLOWS_DIR)

    def test_release_scope_matches_release_please_config_and_pinned_sha(self):
        """INVARIANT: profile, branch, override labels, and immutable CI-esta SHA match release-please-config.json."""
        config = json.loads(RELEASE_PLEASE_CONFIG.read_text(encoding="utf-8"))
        root_package = config["packages"]["."]
        expected_profile = root_package["release-type"]
        expected_branch = f"release-please--branches--main--components--{root_package['package-name']}"

        workflow = _load_yaml(CI_WORKFLOW)
        pr_trigger = workflow[True]["pull_request"]
        self.assertIn("labeled", pr_trigger["types"])
        self.assertIn("unlabeled", pr_trigger["types"])
        self.assertIn("workflow_dispatch", workflow[True])

        planner = workflow["jobs"]["select-tests"]
        self.assertEqual(planner["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertEqual(set(planner["outputs"]), {"lanes", "release-only"})
        self.assertEqual(planner["outputs"]["release-only"], "${{ steps.release.outputs.release-only || 'false' }}")

        steps = planner["steps"]
        checkout_idx = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/checkout@"))
        release_idx = next(i for i, step in enumerate(steps) if step.get("id") == "release")
        select_idx = next(i for i, step in enumerate(steps) if step.get("id") == "select")
        self.assertLess(checkout_idx, release_idx)
        self.assertLess(release_idx, select_idx)

        checkout_with = steps[checkout_idx].get("with", {})
        self.assertEqual(checkout_with.get("fetch-depth"), 0)
        self.assertNotIn("ref", checkout_with)

        release_step = steps[release_idx]
        self.assertEqual(release_step["uses"], RELEASE_SCOPE_ACTION)
        self.assertIn("github.event_name == 'pull_request'", release_step["if"])
        self.assertIn(expected_branch, release_step["if"])
        self.assertEqual(
            release_step["with"],
            {
                "profile": expected_profile,
                "branch": expected_branch,
                "override-labels": OVERRIDE_LABEL,
            },
        )

        select_step = steps[select_idx]
        self.assertEqual(select_step["uses"], PLAN_WORK_ACTION)
        self.assertEqual(select_step["if"], "${{ steps.release.outputs.release-only != 'true' }}")
        self.assertEqual(select_step["with"].get("full", "auto"), "auto")

    def test_validation_gate_native_waiver_preserves_packaging_and_fail_closed_fallbacks(self):
        """INVARIANT: Gate waives only listed ordinary suites; build/lint/ci-contracts/select-tests stay mandatory."""
        workflow = _load_yaml(CI_WORKFLOW)
        jobs = workflow["jobs"]
        gate = jobs["validation-gate"]
        gate_step = next(step for step in gate["steps"] if "validation-gate" in step.get("uses", ""))
        self.assertEqual(gate_step["uses"], VALIDATION_GATE_ACTION)

        gate_with = gate_step["with"]
        self.assertEqual(gate_with["release-job"], "select-tests")
        self.assertEqual(gate_with["release-only"], "${{ needs.select-tests.outputs.release-only }}")

        lane_jobs = json.loads(gate_with["lane-jobs"])
        waived = json.loads(gate_with["release-waive"])
        self.assertEqual(len(waived), len(set(waived)))
        waived_set = set(waived)

        # Packaging/integrity (build), planner, lint, and workflow/link checks are never waived.
        self.assertTrue(waived_set.isdisjoint(MANDATORY_ON_RELEASE_JOBS), waived_set & MANDATORY_ON_RELEASE_JOBS)
        expected_waived = set(lane_jobs) - {"build"}
        self.assertEqual(waived_set, expected_waived)

        # Packaging runs on Release Please PRs (whether verified or fail-closed), planner errors,
        # or package-lane changes, and stays skipped on unrelated docs-only PRs.
        build_if = jobs["build"]["if"]
        self.assertIn("needs.select-tests.result != 'success'", build_if)
        self.assertIn("needs.select-tests.outputs.release-only == 'true'", build_if)
        self.assertIn("release-please--branches--main--components--pytest-obligation", build_if)
        self.assertIn("fromJSON(needs.select-tests.outputs.lanes || '{}').package", build_if)

        # Every waived ordinary suite skips when release-only is true, fails closed on planner error,
        # and guards fromJSON with an empty-object fallback so skipped plan-work never breaks expressions.
        for job_id in waived_set:
            job_if = jobs[job_id]["if"]
            self.assertIn("!cancelled()", job_if, job_id)
            self.assertIn("needs.select-tests.result != 'success'", job_if, job_id)
            self.assertIn("needs.select-tests.outputs.release-only != 'true'", job_if, job_id)
            self.assertIn("fromJSON(needs.select-tests.outputs.lanes || '{}')", job_if, job_id)

        # ci-contracts stays mandatory for workflow validation and doc link checks while guarding pytest ci_tests.
        contracts = jobs["ci-contracts"]
        self.assertEqual(contracts["if"], "${{ !cancelled() }}")
        pytest_step = next(step for step in contracts["steps"] if "pytest ci_tests" in step.get("run", ""))
        self.assertIn("needs.select-tests.result != 'success'", pytest_step["if"])
        self.assertIn("needs.select-tests.outputs.release-only != 'true'", pytest_step["if"])
        self.assertIn("fromJSON(needs.select-tests.outputs.lanes || '{}').contracts", pytest_step["if"])
        check_workflow_step = next(
            step for step in contracts["steps"] if "ci-esta check-workflow" in step.get("run", "")
        )
        self.assertNotIn("if", check_workflow_step)
        self.assertIn("selector_requirement.py", check_workflow_step["run"])
        check_docs_step = next(step for step in contracts["steps"] if "scripts/ci/check_docs.py" in step.get("run", ""))
        self.assertNotIn("if", check_docs_step)

    def test_publish_and_tag_workflows_retain_exact_main_ci_verification(self):
        """INVARIANT: Release tagging/PyPI publish and package subtree still require green main push CI."""
        release = _load_yaml(RELEASE_WORKFLOW)
        self.assertEqual(release[True]["workflow_run"]["workflows"], ["CI"])
        self.assertEqual(release[True]["workflow_run"]["branches"], ["main"])
        build_steps = "\n".join(step.get("run", "") for step in release["jobs"]["build"]["steps"])
        self.assertIn(
            "actions/workflows/ci.yml/runs?branch=main&event=push&status=success&head_sha=$source_sha", build_steps
        )
        self.assertIn("twine check --strict", build_steps)
        self.assertIn("move-major-tag", release["jobs"])

        package = _load_yaml(PACKAGE_WORKFLOW)
        publish_steps = "\n".join(step.get("run", "") for step in package["jobs"]["publish"]["steps"])
        self.assertIn(
            "actions/workflows/ci.yml/runs?branch=main&event=push&status=success&head_sha=$source_sha", publish_steps
        )


if __name__ == "__main__":
    unittest.main()
