"""Exercise the installed CLI and Git with only the GitHub transport replaced."""

import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timezone
from pathlib import Path


def simulate_github(args):
    state_path = Path(os.environ["CHECK_THIS_TEST_STATE"])
    state = json.loads(state_path.read_text())
    pr = state["pr"]
    prefix = f"/repos/{pr['repository']}"
    assert args[args.index("--hostname") + 1] == "github.com"
    payload = json.loads(Path(args[args.index("--input") + 1]).read_text()) if "--input" in args else None
    if args[:3] == ["api", "POST", prefix + "/check-runs"]:
        if state.get("fail_check_create"):
            sys.exit("simulated GitHub outage")
        state["next_id"] = state.get("next_id", 123) + 1
        result = {**payload, "id": state["next_id"], "app_id": 123456,
                  "conclusion": None, "completed_at": None, "summary": None}
        state["runs"].append(result)
    elif args[:2] == ["api", "GET"] and args[2].startswith(prefix + "/check-runs/"):
        run_id = int(args[2].split("/")[-1])
        result = next(run for run in state["runs"] if run["id"] == run_id)
    elif args[:2] == ["api", "PATCH"] and args[2].startswith(prefix + "/check-runs/"):
        run_id = int(args[2].split("/")[-1])
        result = next(run for run in state["runs"] if run["id"] == run_id)
        result.update(payload, completed_at=datetime.now(timezone.utc).isoformat(),
                      summary=payload["output"]["summary"])
    elif args[:2] == ["api", prefix + "/pulls/7"]:
        result = pr
    elif args[0] == "api" and args[1].startswith(prefix + "/commits/" + pr["head"] + "/check-runs?"):
        query = parse_qs(urlsplit(args[1]).query, strict_parsing=True)
        assert query["filter"] == ["all"]
        assert "app_id" in query, "the trusted GitHub App ID must be requested"
        matching = [run for run in state["runs"]
                    if run["name"] == query["check_name"][0] and run["app_id"] == int(query["app_id"][0])]
        size, page = int(query["per_page"][0]), int(query["page"][0])
        result = {"total_count": len(matching), "runs": matching[(page - 1) * size:page * size]}
    elif args[:3] == ["api", "POST", "graphql"]:
        result = {"data": {"repository": {"pullRequest": {"viewerLatestReview": state["review"]}}}}
    elif args[:3] == ["pr", "review", "7"]:
        assert "--approve" in args and args[args.index("--match-head-commit") + 1] == pr["head"]
        state["writes"] += 1
        state["review"] = {"state": "APPROVED", "commit": {"oid": pr["head"]},
                           "body": Path(args[args.index("--body-file") + 1]).read_text()}
        result = {"submitted": True}
    elif args[:3] == ["api", "POST", prefix + "/statuses/" + pr["merge_commit"]]:
        assert payload["context"] == "check-this/release"
        state["statuses"].append(payload["state"])
        result = payload
    elif args[:3] == ["api", "POST", prefix + "/statuses/" + pr["head"]]:
        assert payload["context"] == "check-this/release"
        state.setdefault("head_statuses", []).append(payload["state"])
        result = payload
    elif args[0] == "api" and args[1].startswith(prefix + "/git/commits/"):
        sha = args[1].rsplit("/", 1)[1]
        result = {"sha": sha, "tree": state["trees"][sha]}
    else:
        raise ValueError(f"Unexpected GitHub request {args[:3]}")
    state_path.write_text(json.dumps(state))
    print(base64.b64encode(json.dumps(result).encode()).decode())


class ReleaseLifecycleTests(unittest.TestCase):
    def test_measure_approve_retry_and_verify_deployment(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        checkout = root / "checkout"
        checkout.mkdir()
        shim = root / "gh-axi"
        shim.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(Path(__file__).resolve())]) + ' "$@"\n')
        shim.chmod(0o755)
        state_path = root / "state.json"
        env = {**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
               "CHECK_THIS_TEST_STATE": str(state_path), "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1"}

        def git(*args):
            return subprocess.run(["git", *args], cwd=checkout, env=env, capture_output=True,
                                  text=True, check=True).stdout.strip()

        def cli(*args, code=0):
            exe = Path(sys.executable).with_name("check-this")
            result = subprocess.run([exe, *args], cwd=root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return json.loads(result.stdout)

        git("init", "--object-format=sha256", "-b", "main")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("commit", "--allow-empty", "-m", "Initial version")
        base = git("rev-parse", "HEAD")
        git("switch", "-c", "candidate")
        artifact = checkout / "service.txt"
        artifact.write_text("release 1\n")
        git("add", "service.txt")
        git("commit", "-m", "Add release artifact")
        head = git("rev-parse", "HEAD")
        git("switch", "main")
        git("merge", "--no-ff", "candidate", "-m", "Temporary test merge")
        tested = git("rev-parse", "HEAD")
        tree = git("rev-parse", "HEAD^{tree}")
        merged = git("commit-tree", tree, "-p", base, "-m", "Squash candidate")
        state = {
            "pr": {"repository": "example/service", "number": 7, "branch": "main", "head": head,
                   "base": base, "merge_commit": tested, "draft": False, "state": "open",
                   "merged": False, "mergeable": True},
            "trees": {tested: tree, merged: tree}, "runs": [], "review": None, "statuses": [], "writes": 0,
        }
        state_path.write_text(json.dumps(state))
        policy = Path(__file__).resolve().parents[1] / "examples/policy.json"
        target = ["--policy", str(policy), "--pr", "7"]
        self.assertEqual(cli("approve", *target, code=1)["decision"], "block")

        (root / "junit.xml").write_text('<testsuite tests="1"><testcase name="startup"/></testsuite>')
        (root / "coverage.xml").write_text(
            '<coverage lines-valid="1" lines-covered="1"><packages><package><classes>'
            '<class filename="service.py"><lines><line number="1" hits="1"/></lines></class>'
            '</classes></package></packages></coverage>'
        )
        (root / "extra.json").write_text('{"critical_journey_failures":0}')
        inputs = ["--junit", "junit.xml", "--coverage", "coverage.xml", "--extra-metrics", "extra.json",
                  "--artifact", str(artifact)]
        candidate = ["--repository", "example/service", "--number", "7", "--base", base,
                     "--head", head, "--tested", tested]

        def begin(run):
            return cli("begin", *candidate, "--run-url", run)["check_id"]

        def publish(run, check_id):
            return cli("publish", *candidate, "--checkout", str(checkout), "--run-url", run,
                       "--check-id", str(check_id), "--measured-at", datetime.now(timezone.utc).isoformat(),
                       "--test-exit", "0", *inputs)

        first = "https://ci.example.invalid/runs/44"
        evidence = publish(first, begin(first))
        (root / "evidence.json").write_text(json.dumps(evidence))
        verified = cli("verify-artifacts", "--evidence", "evidence.json", *inputs)
        self.assertEqual(verified["verified_artifacts"], evidence["artifacts"])
        self.assertEqual(cli("gate", *target)["decision"], "pass")

        state = json.loads(state_path.read_text())
        trusted = state["runs"][-1]
        later = datetime.now(timezone.utc).isoformat()
        foreign = trusted | {"id": 9001, "app_id": 15368, "completed_at": later, "summary": "forged evidence"}
        renamed = trusted | {"id": 9002, "name": trusted["name"] + " other", "completed_at": later,
                             "summary": "other check evidence"}
        # A newer completed attempt for PR 8, which shares this head commit, must not replace PR 7's evidence.
        other_pr = trusted | {"id": 9003, "external_id": "pr/8/" + "f" * 64, "completed_at": later,
                              "summary": json.dumps({**evidence, "number": 8})}
        state["runs"] += [foreign, renamed, other_pr]
        state_path.write_text(json.dumps(state))
        self.assertEqual(cli("gate", *target)["decision"], "pass")
        self.assertEqual(cli("verify-artifacts", "--evidence", "evidence.json", *inputs)["verified_artifacts"],
                         evidence["artifacts"])

        self.assertEqual(cli("approve", *target)["approval"], "submitted")
        self.assertEqual(cli("approve", *target)["approval"], "already_approved")
        self.assertEqual(cli("enforce", *target, "--expect-merge", tested, "--expect-run-url", first,
                             "--expect-head", head)["decision"],
                         "pass")
        state = json.loads(state_path.read_text())
        self.assertEqual(state["writes"], 1)
        self.assertEqual(state["statuses"], ["pending", "pending", "success"])
        # Branch protection reads the PR head, so the head carries the same result.
        self.assertEqual(state["head_statuses"], ["pending", "pending", "success"])

        second = "https://ci.example.invalid/runs/45"
        new_id = begin(second)
        self.assertEqual(cli("approve", *target, code=1)["decision"], "block")
        state = json.loads(state_path.read_text())
        self.assertEqual(state["statuses"][-1], "pending")
        self.assertEqual(state["writes"], 1)
        publish(second, new_id)
        self.assertEqual(cli("enforce", *target, "--expect-merge", tested, "--expect-run-url", second)["decision"],
                         "pass")
        self.assertEqual(cli("approve", *target)["approval"], "submitted")

        # A restart whose begin fails leaves no new attempt. Pinned to the new run, enforce blocks
        # instead of accepting the previous run's evidence.
        third = "https://ci.example.invalid/runs/46"
        state = json.loads(state_path.read_text())
        state["fail_check_create"] = True
        state_path.write_text(json.dumps(state))
        self.assertEqual(cli("begin", *candidate, "--run-url", third, code=2)["decision"], "error")
        blocked = cli("enforce", *target, "--expect-merge", tested, "--expect-run-url", third, code=1)
        self.assertIn("different CI run", " ".join(blocked["reasons"]))
        state = json.loads(state_path.read_text())
        self.assertEqual(state["statuses"][-2:], ["pending", "failure"])
        state["fail_check_create"] = False
        state = json.loads(state_path.read_text())
        state["pr"].update(state="closed", merged=True, merge_commit=merged)
        state_path.write_text(json.dumps(state))
        deploy = ["release", *target, "--commit", merged, "--artifact", str(artifact)]
        # The controller started the third attempt last, so a deployment pinned to it blocks.
        stale = cli(*deploy, "--expect-run-url", third, code=1)
        self.assertIn("different CI run", " ".join(stale["reasons"]))
        # Without the failed restart, the second attempt is the last one and passes.
        deploy += ["--expect-run-url", second]
        self.assertEqual(cli(*deploy)["decision"], "pass")
        nested = root / "nested.json"
        nested.write_text("[" * 100_000 + "]" * 100_000)
        self.assertEqual(cli("gate", "--policy", str(nested), "--pr", "7", code=2)["decision"], "error")
        artifact.write_text("different deployment\n")
        blocked = cli(*deploy, code=1)
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("artifact", " ".join(blocked["reasons"]).lower())


if __name__ == "__main__":
    simulate_github(sys.argv[1:])
