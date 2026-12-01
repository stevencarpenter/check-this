import json
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from check_this.gate import Policy, decide, enforce, evaluate, strict_json

POLICY = Path(__file__).resolve().parents[1] / "examples" / "policy.json"


class GateTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy.load(POLICY)
        self.api = Mock()
        self.pr = dict(repository=self.policy.repository, branch=self.policy.branch, state="open", number=12,
                       head="a"*40, base="b"*40, merge_commit="c"*40, mergeable=True, draft=False, merged=False)
        self.api.pull.return_value = self.pr
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.metrics = {key: rule.value for key, rule in self.policy.rules.items()}
        self.data = dict(version=1, repository=self.policy.repository, number=12, head=self.pr["head"],
                         base=self.pr["base"], tested=self.pr["merge_commit"], metrics=self.metrics,
                         measured_at=self.now.isoformat(), run_url="https://ci.example/runs/99",
                         artifacts={"junit":"1"*64, "coverage":"2"*64, "artifact":"3"*64, "extra_metrics":"4"*64})
        self.run = dict(name=self.policy.check_name, id=54, app_id=self.policy.app_id, head_sha=self.pr["head"],
                        status="completed", conclusion="success", completed_at=self.now.isoformat())
        self.api.already_approved.return_value = False
        self.api.tree.return_value = "d"*40

    def run_check(self, **changes):
        return {**self.run, "summary": json.dumps(self.data), **changes}

    def decision(self, **params):
        self.api.runs.return_value = [self.run_check()]
        return decide(self.api, self.policy, 12, approve=True, **params)

    def test_passing_approval_records_measurements_and_retries(self):
        result = self.decision()
        self.assertEqual(result["approval"], "submitted")
        self.assertTrue(all(row["passed"] for row in result["metrics"]))
        repository, number, head, body = self.api.approve.call_args.args
        self.assertEqual((repository, number, head), (self.policy.repository, 12, self.pr["head"]))
        self.assertIn(self.policy.digest(), body)
        self.assertIn("| line_coverage_bp | 9000 | min 9000 |", body)
        self.api.already_approved.return_value = True
        self.assertEqual(self.decision()["approval"], "already_approved")
        self.api.approve.assert_called_once()

    def test_policy_floors_and_strict_types(self):
        for changes in [
            {"app_id":15368}, {"max_age_minutes":0}, {"version":True}, {"rules":{}},
            {"rules":{**self.policy.rules, "tests_passed":{"op":"min","value":0}}},
            {"rules":{**self.policy.rules, "test_exit_code":{"op":"max","value":1}}},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Policy.model_validate(self.policy.model_dump() | changes)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            strict_json('{"app_id":1, "app_id":2}')

    def test_thresholds_and_missing_measurements(self):
        for name, value in [("tests_failed", 1), ("line_coverage_bp", 8999), ("tests_passed", 0),
                            ("critical_journey_failures", None), ("test_exit_code", 2)]:
            with self.subTest(name=name):
                metrics = self.metrics.copy()
                if value is None:
                    del metrics[name]
                else:
                    metrics[name] = value
                self.data["metrics"] = metrics
                result = self.decision()
                row = next(r for r in result["metrics"] if r["name"] == name)
                self.assertEqual((result["decision"], row["observed"], row["passed"]), ("block", value, False))
        self.api.approve.assert_not_called()

    def test_invalid_envelopes(self):
        data = deepcopy(self.data)
        for changes in [
            {"number": True}, {"repository":"other/repo"}, {"head":"0"*40}, {"base":"0"*40},
            {"tested":"0"*40}, {"number":42}, {"artifacts":{"junit":"1"*64}},
            {"metrics":self.metrics | {"tests_failed":False}}, {"run_url":"file:///tmp/r"},
            {"measured_at":(self.now - timedelta(minutes=61)).isoformat()},
            {"measured_at":(self.now + timedelta(seconds=2)).isoformat()}, {"measured_at":"2025-01-02"},
        ]:
            with self.subTest(changes=changes):
                self.data = data | changes
                self.assertEqual(self.decision()["decision"], "block")
        self.api.approve.assert_not_called()

    def test_no_approval_for_untrusted_or_incomplete_run(self):
        good = self.run_check()
        for checks in [[], [good, good], [good | {"app_id":42}], [good | {"head_sha":"f"*40}],
                       [good | {"status":"queued"}], [good | {"conclusion":"skipped"}],
                       [good | {"summary":"{}"}], [good | {"completed_at":None}]]:
            with self.subTest(checks=checks):
                self.api.runs.return_value = checks
                self.assertEqual(decide(self.api, self.policy, 12, approve=True)["decision"], "block")
        self.api.approve.assert_not_called()

    def test_invalid_pr_state(self):
        for changes in [{"state":"closed"}, {"branch":"other"}, {"draft":True}, {"mergeable":None},
                        {"merge_commit":None}, {"mergeable":False}]:
            with self.subTest(changes=changes):
                self.api.pull.return_value = self.pr | changes
                self.assertEqual(self.decision()["decision"], "block")
        self.api.runs.assert_not_called()
        self.api.approve.assert_not_called()

    def test_changed_measurement_or_merge_blocks_before_submission(self):
        for field in ["measurement", "merge"]:
            self.api.pull.side_effect = None
            self.api.runs.side_effect = None
            if field == "merge":
                self.api.pull.side_effect = [self.pr, self.pr | {"merge_commit":"f"*40}]
            else:
                self.api.runs.side_effect = [[self.run_check()], [self.run_check(id=55)]]
            with self.subTest(field=field):
                self.assertEqual(self.decision()["decision"], "block")
        self.api.approve.assert_not_called()

    def test_enforcement_marks_block_and_infrastructure_failure(self):
        self.data["metrics"]["test_exit_code"] = 1
        self.api.runs.return_value = [self.run_check()]
        result = enforce(self.api, self.policy, 12, self.pr["merge_commit"])
        self.assertEqual(result["decision"], "block")
        self.assertEqual([c.args[2] for c in self.api.gate_status.call_args_list], ["pending","failure"])
        self.api.pull.side_effect = ValueError("API unavailable")
        with self.assertRaisesRegex(ValueError, "API unavailable"):
            enforce(self.api, self.policy, 12, self.pr["merge_commit"])
        self.assertEqual(self.api.gate_status.call_args.args[2], "error")

    def test_release_requires_merged_pr_matching_tree_and_exact_bytes(self):
        deployed = "e"*40
        self.api.pull.return_value = self.pr | {"merged":True, "state":"closed", "merge_commit":deployed}
        self.api.runs.return_value = [self.run_check()]
        def release(digest="3"*64):
            return evaluate(self.api, self.policy, 12, release_commit=deployed, artifact_sha256=digest)
        self.assertEqual(release()["decision"], "pass")
        self.assertEqual(release("4"*64)["decision"], "block")
        self.api.tree.side_effect = ["a"*40, "b"*40]
        self.assertEqual(release()["decision"], "block")
        self.api.pull.return_value = self.pr
        self.assertEqual(release()["decision"], "block")
        self.api.approve.assert_not_called()
