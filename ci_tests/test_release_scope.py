"""A metadata-only release bypasses planning without enabling any new builds."""

# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: release-please-config.json

import json
import unittest
from pathlib import Path

import yaml
from ci_esta.testing.gha_expressions import evaluate_value
from ci_esta.testing.workflow_helpers import find_step, gate_requires, job_admitted
from ci_esta.testing.workflow_policy import (
    assert_no_implicit_success_on_skipped_ancestors,
    assert_release_scope_wiring,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


class ReleaseScopeTests(unittest.TestCase):
    def test_verify_only_the_configured_simple_release(self):
        assert_release_scope_wiring(WORKFLOWS)
        assert_no_implicit_success_on_skipped_ancestors(WORKFLOWS)
        package = json.loads((ROOT / "release-please-config.json").read_text())["packages"]["."]
        branch = f"release-please--branches--main--components--{package['package-name']}"
        steps = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["select-tests"]["steps"]
        release = find_step(steps, "release")
        self.assertEqual(package["release-type"], "simple")
        self.assertEqual(release["with"], {"profile": "simple", "branch": branch})
        self.assertTrue(job_admitted(release, {"github": {"event_name": "pull_request", "head_ref": branch}}))

    def test_manifest_only_does_not_build_an_untagged_package_or_rerun_suites(self):
        jobs = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]
        planner = jobs["select-tests"]
        gate = "validation-gate"
        mandatory = {"lint", "ci-contracts", "select-tests"}
        for flag in ("true", "false", ""):
            verified = flag == "true"
            steps = {
                "release": {"outputs": {"release-only": flag}},
                "select": {"outputs": {"lanes": '{"package":true,"core":true}'}},
            }
            self.assertEqual(job_admitted(find_step(planner["steps"], "select"), {"steps": steps}), not verified)
            outputs = {key: evaluate_value(expr, {"steps": steps}) for key, expr in planner["outputs"].items()}
            needs = {"select-tests": {"result": "success", "outputs": outputs}}
            for job in jobs[gate]["needs"]:
                if not verified and job not in {"core", "build"}:
                    continue
                expected = not verified or job in mandatory
                if job != "select-tests":
                    needs[job] = {"result": "skipped"}
                    self.assertEqual(job_admitted(jobs[job], {"needs": needs}), expected, job)
                self.assertEqual(gate_requires(jobs, job, {"needs": needs}, gate=gate), expected, job)
            needs["select-tests"]["result"] = "failure"
            self.assertTrue(gate_requires(jobs, "core", {"needs": needs}, gate=gate))
