import hashlib
import json
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from check_this import gate
from check_this.gate import CLOCK_SKEW_SECONDS, Policy, attempt_id, decide, enforce, evaluate, strict_json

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
                        external_id=attempt_id(12, "e"*64),
                        status="completed", conclusion="success", completed_at=self.now.isoformat())
        self.api.already_approved.return_value = False
        self.api.tree.return_value = "d"*40

    def run_check(self, **changes):
        return {**self.run, "summary": json.dumps(self.data), **changes}

    def decision(self, **params):
        self.api.runs.return_value = [self.run_check()]
        return decide(self.api, self.policy, 12, approve=True, **params)

    def assert_blocked(self, result, reason):
        self.assertEqual(result["decision"], "block")
        self.assertIn(reason, " ".join(result["reasons"]))

    def frozen(self, now):
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return now
        return patch.object(gate, "datetime", Frozen)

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
        # A dismissal during the refresh submits a new approval instead of reporting the old one.
        self.api.already_approved.side_effect = [True, False]
        self.assertEqual(self.decision()["approval"], "submitted")
        self.assertEqual(self.api.approve.call_count, 2)

    def test_policy_floors_and_strict_types(self):
        for changes in [
            {"app_id":15368}, {"max_age_minutes":0}, {"version":True}, {"rules":{}},
            {"rules":{**self.policy.rules, "tests_passed":{"op":"min","value":0}}},
            {"rules":{**self.policy.rules, "test_exit_code":{"op":"max","value":1}}},
            {"rules":{**self.policy.rules, "tests_failed":{"op":"max","value":1}}},
            {"rules":{**self.policy.rules, "tests_passed":{"op":"max","value":5}}},
            {"rules":{k: v for k, v in self.policy.rules.items() if k != "tests_failed"}},
            {"rules":{k: v for k, v in self.policy.rules.items() if k != "test_exit_code"}},
            {"max_release_age_minutes":0},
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
        envelope, target = "Invalid measurement envelope", "Measurements refer to a different"
        future = (self.now + timedelta(seconds=CLOCK_SKEW_SECONDS + 60)).isoformat()
        for changes, reason in [
            ({"number": True}, envelope), ({"repository":"other/repo"}, target), ({"head":"0"*40}, target),
            ({"base":"0"*40}, target), ({"tested":"0"*40}, target), ({"number":42}, target),
            ({"artifacts":{"junit":"1"*64}}, envelope), ({"metrics":self.metrics | {"tests_failed":False}}, envelope),
            ({"run_url":"file:///tmp/r"}, envelope),
            ({"measured_at":(self.now - timedelta(minutes=61)).isoformat()}, "Test run expired"),
            ({"measured_at":future}, "later than the check completion"), ({"measured_at":"2025-01-02"}, envelope),
        ]:
            with self.subTest(changes=changes):
                self.data = data | changes
                self.assert_blocked(self.decision(), reason)
        self.api.approve.assert_not_called()

    def test_clock_skew_allowance_and_age_boundary(self):
        within = timedelta(seconds=CLOCK_SKEW_SECONDS - 10)
        beyond = timedelta(seconds=CLOCK_SKEW_SECONDS + 10)
        with self.frozen(self.now):
            self.data["measured_at"] = (self.now + within).isoformat()
            self.run["completed_at"] = (self.now + within).isoformat()
            self.assertEqual(self.decision()["decision"], "pass")
            self.run["completed_at"] = self.now.isoformat()
            self.assertEqual(self.decision()["decision"], "pass")  # Runner clock ahead of GitHub.
            self.run["completed_at"] = (self.now + beyond).isoformat()
            self.assert_blocked(self.decision(), "in the future")
            self.data["measured_at"] = self.run["completed_at"] = (self.now - timedelta(minutes=60)).isoformat()
            self.assertEqual(self.decision()["decision"], "pass")
            self.data["measured_at"] = (self.now - timedelta(minutes=60, seconds=1)).isoformat()
            self.assert_blocked(self.decision(), "Test run expired")

    def test_unparseable_summary_blocks_and_marks_error(self):
        self.api.runs.return_value = [self.run_check(summary="[" * 200000 + "]" * 200000)]
        self.assert_blocked(evaluate(self.api, self.policy, 12), "Invalid measurement envelope")
        self.api.pull.side_effect = RecursionError()
        with self.assertRaises(RecursionError):
            enforce(self.api, self.policy, 12, self.pr["merge_commit"])
        self.assertEqual(self.api.gate_status.call_args.args[2], "error")

    def test_no_approval_for_untrusted_or_incomplete_run(self):
        good = self.run_check()
        count, state, envelope = "Expected measurement attempts", "must complete successfully", "Invalid measurement"
        for checks, reason in [([], count), ([good, good], count), ([good | {"app_id":42}], count),
                               ([good | {"head_sha":"f"*40}], state), ([good | {"status":"queued"}], state),
                               ([good | {"conclusion":"skipped"}], state), ([good | {"summary":"{}"}], envelope),
                               ([good | {"completed_at":None}], envelope)]:
            with self.subTest(checks=checks):
                self.api.runs.return_value = checks
                self.assert_blocked(decide(self.api, self.policy, 12, approve=True), reason)
        self.api.runs.assert_called_with(self.policy.repository, self.pr["head"], self.policy.check_name,
                                         self.policy.app_id)
        self.api.approve.assert_not_called()

    def test_newest_attempt_for_this_pr_is_authoritative(self):
        ours = self.run_check()
        other_pr = self.run_check(id=90, external_id=attempt_id(13, "f"*64),
                                  summary=json.dumps({**self.data, "number": 13}))
        self.api.runs.return_value = [ours, other_pr]
        self.assertEqual(evaluate(self.api, self.policy, 12)["evidence"]["id"], 54)
        self.assertEqual(evaluate(self.api, self.policy, 12)["decision"], "pass")
        for newer, reason in [
            (self.run_check(id=60, status="in_progress", conclusion=None, completed_at=None, summary=None),
             "latest measurement attempt"),
            (self.run_check(id=60, conclusion="failure"), "latest measurement attempt"),
        ]:
            with self.subTest(newer=newer["status"]):
                # Listed first, as a completion-ordered list would place an older finished attempt.
                self.api.runs.return_value = [ours, newer]
                self.assert_blocked(evaluate(self.api, self.policy, 12), reason)
        for unattributed in [None, "e"*64, attempt_id(1, "e"*64), "pr/12"]:
            with self.subTest(external_id=unattributed):
                self.api.runs.return_value = [self.run_check(external_id=unattributed)]
                self.assert_blocked(evaluate(self.api, self.policy, 12), "Expected measurement attempts")

    def test_expected_run_url_rejects_evidence_from_an_earlier_run(self):
        self.api.runs.return_value = [self.run_check()]
        current = self.data["run_url"]
        self.assertEqual(evaluate(self.api, self.policy, 12, expected_run_url=current)["decision"], "pass")
        restarted = "https://ci.example/runs/100"
        self.assert_blocked(evaluate(self.api, self.policy, 12, expected_run_url=restarted), "different CI run")
        result = enforce(self.api, self.policy, 12, self.pr["merge_commit"], restarted)
        self.assertEqual(result["decision"], "block")
        self.assertEqual(self.api.gate_status.call_args.args[2], "failure")
        self.assertEqual(self.decision(expected_run_url=restarted)["decision"], "block")
        self.api.approve.assert_not_called()
        with self.assertRaises(ValueError):
            evaluate(self.api, self.policy, 12, expected_run_url="")

    def test_invalid_pr_state(self):
        for changes in [{"state":"closed"}, {"branch":"other"}, {"draft":True}, {"mergeable":None},
                        {"merge_commit":None}, {"mergeable":False}]:
            with self.subTest(changes=changes):
                self.api.pull.return_value = self.pr | changes
                self.assertEqual(self.decision()["decision"], "block")
        self.api.runs.assert_not_called()
        self.api.approve.assert_not_called()

    def test_changed_measurement_or_merge_blocks_before_submission(self):
        for field in ["measurement", "merge", "head"]:
            self.api.pull.side_effect = None
            self.api.runs.side_effect = None
            if field == "merge":
                self.api.pull.side_effect = [self.pr, self.pr | {"merge_commit":"f"*40}]
            elif field == "head":
                self.api.pull.side_effect = [self.pr, self.pr | {"head":"9"*40}]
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

    def test_enforcement_sets_the_status_on_the_measured_head(self):
        self.api.runs.return_value = [self.run_check()]
        merge, head = self.pr["merge_commit"], self.pr["head"]
        self.assertEqual(enforce(self.api, self.policy, 12, merge, expected_head=head)["decision"], "pass")
        self.assertEqual([c.args[1:3] for c in self.api.gate_status.call_args_list],
                         [(merge, "pending"), (head, "pending"), (merge, "success"), (head, "success")])
        self.api.gate_status.reset_mock()
        # A head that moved after measurement gets a failure, never the old success.
        result = enforce(self.api, self.policy, 12, merge, expected_head="9"*40)
        self.assert_blocked(result, "head the controller measured")
        self.assertEqual([c.args[1:3] for c in self.api.gate_status.call_args_list][-2:],
                         [(merge, "failure"), ("9"*40, "failure")])

    def test_release_requires_merged_pr_matching_tree_and_exact_bytes(self):
        deployed = "e"*40
        self.api.pull.return_value = self.pr | {"merged":True, "state":"closed", "merge_commit":deployed}
        self.api.runs.return_value = [self.run_check()]
        def release(digest="3"*64, policy=self.policy):
            return evaluate(self.api, policy, 12, release_commit=deployed, artifact_sha256=digest)
        self.assertEqual(release()["decision"], "pass")
        self.api.tree.assert_any_call(self.policy.repository, deployed)
        self.api.tree.assert_any_call(self.policy.repository, self.pr["merge_commit"])
        self.assert_blocked(release("4"*64), "artifact SHA-256")
        self.api.tree.side_effect = ["a"*40, "b"*40]
        self.assert_blocked(release(), "source tree differs")
        self.api.tree.side_effect = None
        self.api.pull.return_value = self.pr | {"merged":True, "state":"closed", "merge_commit":"f"*40}
        self.assert_blocked(release(), "deployment revision")
        self.api.pull.return_value = self.pr
        self.assert_blocked(release(), "deployment revision")
        self.api.approve.assert_not_called()

    def test_release_age_limit(self):
        deployed = "e"*40
        self.api.pull.return_value = self.pr | {"merged":True, "state":"closed", "merge_commit":deployed}
        self.data["measured_at"] = self.run["completed_at"] = (self.now - timedelta(hours=2)).isoformat()
        self.api.runs.return_value = [self.run_check()]
        def release(policy):
            return evaluate(self.api, policy, 12, release_commit=deployed, artifact_sha256="3"*64)
        self.assert_blocked(release(self.policy), "limit is 60 minutes")
        relaxed = Policy.model_validate(self.policy.model_dump(exclude_none=True) | {"max_release_age_minutes": 1440})
        self.assertEqual(release(relaxed)["decision"], "pass")
        self.api.pull.return_value = self.pr
        self.assert_blocked(evaluate(self.api, relaxed, 12), "limit is 60 minutes")

    def test_unset_release_age_keeps_policy_digest(self):
        fields = self.policy.model_dump(exclude={"max_release_age_minutes"})
        legacy = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(self.policy.digest(), hashlib.sha256(legacy).hexdigest())
