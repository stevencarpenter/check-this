import base64
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from check_this.github import GitHub

HEAD = "b" * 40
BASE = "a" * 40
REPOSITORY = "org/repo"
BODY = "Verified evidence\n\nRun 42 passed."


def encoded(value):
    return base64.b64encode(json.dumps(value).encode()).decode() + "\n"


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path.cwd()
        self.github = GitHub(self.directory)
        patcher = patch("check_this.github.run")
        self.run = patcher.start()
        self.addCleanup(patcher.stop)

    def test_pull_matches_base_repository_and_number(self):
        data = dict(repository=REPOSITORY, number=12, branch="main", head=HEAD, base=BASE,
                    state="open", draft=False, merged=False, mergeable=True, merge_commit="d" * 40)
        self.run.return_value = encoded(data)
        self.assertEqual(self.github.pull(REPOSITORY, 12), data)
        with self.assertRaisesRegex(ValueError, "different PR number"):
            self.github.pull(REPOSITORY, 11)
        with self.assertRaisesRegex(ValueError, "different PR repository"):
            self.github.pull("other/repo", 12)

    def test_target_parameters_validated_before_invocation(self):
        for target in ["org/..", "../repo", "-R owner/repo", "org/path/repo", "org/repo?token"]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.github.approve(target, 2, HEAD, BODY)
        for number in [-2, "12", True]:
            with self.subTest(number=number), self.assertRaises(ValueError):
                self.github.approve(REPOSITORY, number, HEAD, BODY)
        for invalid in ["HEAD", "a" * 39, "a" * 41, "a" * 63, "a" * 65, "g" * 64, "a" * 64 + "\n"]:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "commit SHA"):
                self.github.approve(REPOSITORY, 1, invalid, BODY)
        self.run.assert_not_called()

    def test_check_name_is_url_encoded_and_results_bound(self):
        name = "release / verify & publish"
        check = dict(id=10, app_id=7, head_sha=HEAD, name=name, status="in_progress",
                     conclusion=None, completed_at=None, summary=None, html_url="https://github.com")
        self.run.return_value = encoded(dict(total_count=1, runs=[check]))
        self.assertEqual(self.github.runs(REPOSITORY, HEAD, name), [check])
        path = self.run.call_args.args[3]
        self.assertIn("check_name=release+%2F+verify+%26+publish", path)
        self.assertIn("filter=all", path)
        self.assertIn("page=1", path)
        args = self.run.call_args.args
        self.assertEqual(args[args.index("--hostname") + 1], "github.com")
        for wrong in [dict(name="other"), dict(head_sha=BASE), dict(app_id=True)]:
            self.run.return_value = encoded(dict(total_count=1, runs=[check | wrong]))
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.github.runs(REPOSITORY, HEAD, name)

    def test_runs_filters_by_app_id_and_rejects_other_apps(self):
        check = dict(id=10, app_id=7, head_sha=HEAD, name="tests", status="completed",
                     conclusion="success", completed_at="2026-01-01T00:00:00Z", summary="ok",
                     html_url="https://github.com")
        self.run.return_value = encoded(dict(total_count=1, runs=[check]))
        self.assertEqual(self.github.runs(REPOSITORY, HEAD, "tests", 7), [check])
        self.assertIn("app_id=7", self.run.call_args.args[3])
        self.github.runs(REPOSITORY, HEAD, "tests")
        self.assertNotIn("app_id", self.run.call_args.args[3])
        self.run.return_value = encoded(dict(total_count=1, runs=[check | {"app_id": 8}]))
        with self.assertRaisesRegex(ValueError, "different App"):
            self.github.runs(REPOSITORY, HEAD, "tests", 7)

    def test_runs_rejects_invalid_app_id_before_invocation(self):
        for app_id in [True, 0, -1, "7"]:
            with self.subTest(app_id=app_id), self.assertRaises(ValueError):
                self.github.runs(REPOSITORY, HEAD, "tests", app_id)
        self.run.assert_not_called()

    def test_check_runs_are_read_across_pages(self):
        def check(n):
            return dict(id=n, app_id=7, head_sha=HEAD, name="tests", external_id=f"pr/1/{n}", status="completed",
                        conclusion="success", completed_at=None, summary=None, html_url="https://github.com")
        pages = [encoded(dict(total_count=150, runs=[check(n) for n in range(100)])),
                 encoded(dict(total_count=150, runs=[check(n) for n in range(100, 150)]))]
        self.run.side_effect = pages
        self.assertEqual([c["id"] for c in self.github.runs(REPOSITORY, HEAD, "tests", 7)], list(range(150)))
        self.assertIn("page=2", self.run.call_args.args[3])
        for second in [encoded(dict(total_count=151, runs=[check(n) for n in range(100, 150)])),
                       encoded(dict(total_count=150, runs=[]))]:
            self.run.side_effect = [pages[0], second]
            with self.subTest(second=second), self.assertRaisesRegex(ValueError, "incomplete"):
                self.github.runs(REPOSITORY, HEAD, "tests", 7)
        # A row repeated across pages hides another row, even when the count matches.
        self.run.side_effect = [encoded(dict(total_count=101, runs=[check(n) for n in range(100)])),
                                encoded(dict(total_count=101, runs=[check(0)]))]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.github.runs(REPOSITORY, HEAD, "tests", 7)
        self.run.side_effect = [encoded(dict(total_count=1001, runs=[check(n) for n in range(100)]))] * 10
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.github.runs(REPOSITORY, HEAD, "tests", 7)
        self.run.side_effect = [encoded(dict(total_count=1, runs=[check(1) | {"external_id": 5}]))]
        with self.assertRaisesRegex(ValueError, "external ID"):
            self.github.runs(REPOSITORY, HEAD, "tests", 7)

    def test_check_list_must_be_complete(self):
        for value in [dict(total_count=101, runs=[]), {}, None]:
            self.run.return_value = encoded(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.github.runs(REPOSITORY, HEAD, "tests")

    def test_invalid_encoding_and_json_fail_closed(self):
        for raw in ["not base64!", base64.b64encode(b"not json").decode(),
                    base64.b64encode(b'{"name":1,"name":2}').decode()]:
            self.run.return_value = raw
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "invalid JSON"):
                self.github.pull(REPOSITORY, 1)

    def test_idempotency_uses_viewers_current_review_and_exact_evidence(self):
        approved = dict(state="APPROVED", body=BODY, commit={"oid": HEAD})
        for review, expected in [
            (approved, True), (approved | {"state": "DISMISSED"}, False),
            (approved | {"commit": {"oid": BASE}}, False),
            (approved | {"body": BODY + "different evidence"}, False), (None, False),
        ]:
            pr = {"viewerLatestReview": review}
            self.run.return_value = encoded({"data": {"repository": {"pullRequest": pr}}})
            with self.subTest(review=review):
                self.assertEqual(self.github.already_approved(REPOSITORY, 1, HEAD, BODY), expected)
        self.assertIn("viewerLatestReview", " ".join(self.run.call_args.args[1:]))
        self.run.return_value = encoded({"data": {"repository": None}})
        with self.assertRaisesRegex(ValueError, "incomplete review state"):
            self.github.already_approved(REPOSITORY, 1, HEAD, BODY)

    def test_idempotency_query_passes_exact_graphql_variables(self):
        self.run.return_value = encoded({"data": {"repository": {"pullRequest": {"viewerLatestReview": None}}}})
        self.github.already_approved(REPOSITORY, 12, HEAD, BODY)
        args = self.run.call_args.args
        self.assertEqual(args[1:6], ("gh-axi", "api", "POST", "graphql", "--raw-field"))
        pairs = [(args[i], args[i + 1]) for i in range(len(args) - 1) if args[i] in ("--raw-field", "--field")]
        self.assertIn(("--raw-field", "owner=org"), pairs)
        self.assertIn(("--raw-field", "repo=repo"), pairs)
        self.assertIn(("--field", "number=12"), pairs)
        self.assertEqual(sum(key == "--raw-field" and value.startswith("owner=") for key, value in pairs), 1)
        self.assertEqual(sum(key == "--raw-field" and value.startswith("repo=") for key, value in pairs), 1)
        self.assertEqual(sum(key == "--field" for key, _ in pairs), 1)

    def test_pull_rejects_invalid_fields_and_accepts_null_mergeable(self):
        valid = dict(repository=REPOSITORY, number=12, branch="main", head=HEAD, base=BASE,
                     state="open", draft=False, merged=False, mergeable=True, merge_commit=None)
        invalid = [dict(merge_commit="nope"), dict(merge_commit="d" * 39), dict(draft="false"),
                   dict(draft=0), dict(merged="false"), dict(merged=None), dict(state="merged"),
                   dict(state=None), dict(mergeable="true"), dict(mergeable=1), dict(branch=""),
                   dict(branch=None), dict(head="HEAD"), dict(head="a" * 41), dict(base="g" * 40),
                   dict(base=None)]
        for change in invalid:
            self.run.return_value = encoded(valid | change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.github.pull(REPOSITORY, 12)
        for change in [dict(), dict(mergeable=None), dict(state="closed", merged=True)]:
            self.run.return_value = encoded(valid | change)
            with self.subTest(change=change):
                self.assertEqual(self.github.pull(REPOSITORY, 12), valid | change)
        missing = {key: value for key, value in valid.items() if key != "branch"}
        self.run.return_value = encoded(missing)
        with self.assertRaisesRegex(ValueError, "target branch"):
            self.github.pull(REPOSITORY, 12)

    def test_sha256_object_ids_are_accepted(self):
        head, base, merge, tree = "c" * 64, "d" * 64, "e" * 64, "f" * 64
        data = dict(repository=REPOSITORY, number=3, branch="main", head=head, base=base,
                    state="open", draft=False, merged=False, mergeable=None, merge_commit=merge)
        self.run.return_value = encoded(data)
        self.assertEqual(self.github.pull(REPOSITORY, 3), data)
        self.run.return_value = encoded({"sha": head, "tree": tree})
        self.assertEqual(self.github.tree(REPOSITORY, head), tree)
        self.assertEqual(self.run.call_args.args[3], f"/repos/org/repo/git/commits/{head}")
        check = dict(id=10, app_id=7, head_sha=head, name="tests", status="completed",
                     conclusion="success", completed_at="2026-01-01T00:00:00Z", summary="ok",
                     html_url="https://github.com")
        self.run.return_value = encoded(dict(total_count=1, runs=[check]))
        self.assertEqual(self.github.runs(REPOSITORY, head, "tests", 7), [check])
        self.assertIn(f"/commits/{head}/check-runs?", self.run.call_args.args[3])
        self.run.reset_mock()
        self.run.side_effect = None
        self.github.approve(REPOSITORY, 3, head, BODY)
        self.assertEqual(self.run.call_args.args[self.run.call_args.args.index("--match-head-commit") + 1], head)
        status = {"state": "success", "context": "check-this/release", "description": "Passed"}
        self.run.return_value = encoded(status)
        self.github.gate_status(REPOSITORY, head, "success", "Passed")
        self.assertEqual(self.run.call_args.args[4], f"/repos/org/repo/statuses/{head}")

    def test_approval_pins_commit_and_keeps_exact_body(self):
        files = []
        def capture(cwd, *args):
            self.assertEqual(cwd, self.directory)
            self.assertEqual(args[:-1], ("gh-axi", "pr", "review", "12", "-R", REPOSITORY,
                                        "--hostname", "github.com", "--approve", "--match-head-commit",
                                        HEAD, "--body-file"))
            files.append(Path(args[-1]))
            self.assertEqual(files[0].read_text(), BODY)
        self.run.side_effect = capture
        self.github.approve(REPOSITORY, 12, HEAD, BODY)
        self.assertFalse(files[0].exists())

    def test_gate_status_pins_host_context_and_revision(self):
        description = "100% release results " * 15
        expected = {"state": "success", "context": "check-this/release", "description": description[:140]}

        def capture(cwd, *args):
            self.assertEqual(cwd, self.directory)
            self.assertEqual(args[:5], ("gh-axi", "api", "POST", f"/repos/org/repo/statuses/{HEAD}", "--input"))
            self.assertEqual(args[6:8], ("--hostname", "github.com"))
            self.assertEqual(json.loads(Path(args[5]).read_text()), expected)
            return encoded(expected)

        self.run.side_effect = capture
        self.github.gate_status(REPOSITORY, HEAD, "success", description)

    def test_gate_status_rejects_invalid_target_or_state(self):
        for target in [("org/..", HEAD, "failure"), (REPOSITORY, "topic", "pending"),
                       (REPOSITORY, HEAD, "skipped")]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.github.gate_status(*target, "Result")
        self.run.assert_not_called()

    def test_gate_status_requires_acknowledgement(self):
        self.run.return_value = encoded({"state": "success", "context": "other", "description": "Passed"})
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.github.gate_status(REPOSITORY, HEAD, "success", "Passed")

    def test_tree_binds_commit_and_validates_full_tree_sha(self):
        self.run.return_value = encoded({"sha": HEAD, "tree": BASE})
        self.assertEqual(self.github.tree(REPOSITORY, HEAD), BASE)
        self.assertEqual(self.run.call_args.args[3], f"/repos/org/repo/git/commits/{HEAD}")
        for data in [{"sha": BASE, "tree": BASE}, {"sha": HEAD, "tree": None}]:
            self.run.return_value = encoded(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.github.tree(REPOSITORY, HEAD)
