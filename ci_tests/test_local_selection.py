"""The local selective runner must honor CI's non-import reasons for running a lane."""

from unittest.mock import patch

from routing import RoutingSnapshot

from scripts import selective_test


class LocalSelectionTests(RoutingSnapshot):
    def test_environment_change_runs_entire_core_lane_even_alongside_a_test_edit(self):
        for changed in [(".python-version",), (".python-version", "package/tests/core/test_parity.py")]:
            self.selection(*changed)
            with patch.object(selective_test, "ROOT", self.repo):
                plan = selective_test._plan_in_selector_env(self.base, ["core"], working_tree=False)["core"]
            self.assertEqual(plan["mode"], "full")
            self.assertEqual(set(plan["selected"]), {"package/tests/core", "integration_tests/core"})

    def test_full_lane_can_run_with_missing_comparison_history(self):
        with patch.object(selective_test, "ROOT", self.repo):
            plan = selective_test._plan_in_selector_env("missing-base", ["core"], working_tree=True, full=True)
        self.assertEqual(plan["core"]["mode"], "full")
        self.assertEqual(set(plan["core"]["selected"]), {"package/tests/core", "integration_tests/core"})
