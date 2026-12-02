"""Evaluate a trusted operator policy against GitHub-hosted CI measurements."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SHA = re.compile(r"^(?:[0-9a-f]{64}|[0-9a-f]{40})$")
Commit = Annotated[str, Field(pattern=SHA.pattern)]
Metric = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Count = Annotated[int, Field(ge=0, le=2**53 - 1)]
# Allowed disagreement between the CI runner, GitHub, and gate host clocks.
CLOCK_SKEW_SECONDS = 120


def attempt_id(number: int, digest: str) -> str:
    """Return the check run external_id for one measurement attempt on one PR.

    Check runs attach to a head commit, which several PRs can share. The PR prefix assigns each attempt to its PR.
    """
    return f"pr/{number}/{digest}"


def strict_json(raw: str) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key!r}")
            result[key] = value
        return result

    data = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return data


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Rule(StrictModel):
    op: Literal["min", "max"]
    value: Count


class Policy(StrictModel):
    version: int = Field(ge=1, le=1)
    repository: str = Field(pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$")
    branch: str = Field(min_length=1)
    app_id: int = Field(gt=0)
    check_name: str = Field(min_length=1, max_length=100)
    max_age_minutes: int = Field(gt=0)
    max_release_age_minutes: int | None = Field(default=None, gt=0)
    rules: dict[Metric, Rule] = Field(min_length=1, max_length=64)

    @field_validator("app_id")
    @classmethod
    def dedicated_publisher(cls, value: int) -> int:
        if value == 15368:
            raise ValueError("Use a dedicated metrics GitHub App. Shared GitHub Actions jobs can reuse check names.")
        return value

    @model_validator(mode="after")
    def required_test_metrics(self):
        for name in ("tests_failed", "test_exit_code"):
            if self.rules.get(name) != Rule(op="max", value=0):
                raise ValueError(f"Require {name} with max 0.")
        passed = self.rules.get("tests_passed")
        if not passed or passed.op != "min" or passed.value < 1:
            raise ValueError("Require tests_passed with min of at least 1.")
        return self

    @classmethod
    def load(cls, path: Path):
        return cls.model_validate(strict_json(path.read_text(encoding="utf-8")))

    def digest(self) -> str:
        # Omit unset optional fields so that existing policies keep their digest.
        canonical = json.dumps(self.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


class Evidence(StrictModel):
    version: int = Field(ge=1, le=1)
    repository: str
    number: int = Field(gt=0)
    head: Commit
    base: Commit
    tested: Commit
    metrics: dict[Metric, Count]
    measured_at: str
    run_url: str
    artifacts: dict[Literal["junit", "coverage", "extra_metrics", "artifact"], Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]

    @field_validator("artifacts")
    @classmethod
    def required_reports(cls, value):
        if not {"junit", "coverage", "artifact"}.issubset(value):
            raise ValueError("JUnit, coverage, and deployment artifact digests are required.")
        return value

    @model_validator(mode="after")
    def complete_metrics(self):
        required = {"tests_passed", "tests_failed", "tests_skipped", "line_coverage_bp", "test_exit_code"}
        if not required.issubset(self.metrics):
            raise ValueError("Missing built-in CI metrics.")
        if self.metrics["line_coverage_bp"] > 10000 or self.metrics["test_exit_code"] > 255:
            raise ValueError("Coverage or exit code exceeds its valid range.")
        if self.metrics.keys() - required and "extra_metrics" not in self.artifacts:
            raise ValueError("Additional metrics require an artifact digest.")
        return self

    @field_validator("run_url")
    @classmethod
    def run_locator(cls, value):
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Provide a credential-free HTTPS run URL.")
        return value


def evaluate(api, policy: Policy, number: int, expected_merge: str | None = None, *,
             release_commit: str | None = None, artifact_sha256: str | None = None,
             expected_run_url: str | None = None) -> dict:
    if type(number) is not int or number < 1:
        raise ValueError("PR number must be a positive integer.")
    if expected_merge is not None and not SHA.fullmatch(expected_merge):
        raise ValueError("Expected merge revision must be a full GitHub commit SHA.")
    if release_commit is not None and (not SHA.fullmatch(release_commit) or not artifact_sha256):
        raise ValueError("Release verification requires the deployed commit SHA and artifact digest.")
    if expected_run_url is not None and not expected_run_url:
        raise ValueError("Supply a nonempty expected CI run URL.")
    pr = api.pull(policy.repository, number)
    problems = []
    report = {
        "decision": "block", "repository": policy.repository, "number": number,
        "branch": pr["branch"], "base": pr["base"], "head": pr["head"], "tested": pr["merge_commit"],
        "policy_sha256": policy.digest(), "evidence": None, "metrics": [], "reasons": problems,
    }
    if pr["repository"].casefold() != policy.repository.casefold() or pr["number"] != number:
        problems.append("GitHub returned a different pull request.")
    if pr["branch"] != policy.branch:
        problems.append(f"The target branch differs from the configured branch {policy.branch}.")
    if release_commit is not None:
        if pr["state"] != "closed" or pr["merged"] is not True or pr["merge_commit"] != release_commit:
            problems.append("The deployment revision must equal the commit GitHub recorded for this merged PR.")
        report["release_commit"] = release_commit
        report["artifact_sha256"] = artifact_sha256
    elif pr["state"] != "open" or pr["draft"] is not False:
        problems.append("The pull request must be open and ready for review.")
    if (release_commit is None and pr["mergeable"] is not True) or not all(
        isinstance(sha, str) and SHA.fullmatch(sha) for sha in (pr["base"], pr["head"], pr["merge_commit"])
    ):
        problems.append("GitHub has not confirmed a clean merge with known commit IDs.")
    if expected_merge is not None and expected_merge != pr["merge_commit"]:
        problems.append("The requested merge revision differs from GitHub's current merge revision.")
    if problems:
        return report

    runs = api.runs(policy.repository, pr["head"], policy.check_name, policy.app_id)
    prefix = attempt_id(number, "")
    attempts = [r for r in runs if r["name"] == policy.check_name and r["app_id"] == policy.app_id
                and isinstance(r.get("external_id"), str) and r["external_id"].startswith(prefix)]
    ids = [r["id"] for r in attempts]
    if not attempts or len(set(ids)) != len(ids):
        problems.append(f"Expected measurement attempts for PR {number} from app {policy.app_id} with unique IDs. "
                        f"Found {len(attempts)}.")
        return report
    # The newest attempt is authoritative. An unfinished or failed restart blocks older evidence.
    run = max(attempts, key=lambda r: r["id"])
    if run["head_sha"] != pr["head"] or run["status"] != "completed" or run["conclusion"] != "success":
        problems.append("The latest measurement attempt for this PR must complete successfully on the current head.")
        return report
    report["evidence"] = {
        "id": run["id"], "url": f"https://github.com/{policy.repository}/runs/{run['id']}",
        "app_id": policy.app_id, "completed_at": run["completed_at"],
    }
    try:
        completed = datetime.fromisoformat(run["completed_at"])
        evidence = Evidence.model_validate(strict_json(run["summary"]))
        measured = datetime.fromisoformat(evidence.measured_at)
        now = datetime.now(timezone.utc)
        if completed.utcoffset() is None or measured.utcoffset() is None:
            raise ValueError("Timezone missing.")
        max_age = policy.max_age_minutes
        if release_commit is not None and policy.max_release_age_minutes is not None:
            max_age = policy.max_release_age_minutes
        age_seconds = (now - measured).total_seconds()
        if (measured - completed).total_seconds() > CLOCK_SKEW_SECONDS:
            problems.append("The measurement time is later than the check completion time.")
        elif (completed - now).total_seconds() > CLOCK_SKEW_SECONDS or age_seconds < -CLOCK_SKEW_SECONDS:
            problems.append(f"Evidence timestamps are more than {CLOCK_SKEW_SECONDS} seconds in the future.")
        elif age_seconds > max_age * 60:
            problems.append(f"Test run expired. The limit is {max_age} minutes.")
        report["evidence"]["measurement"] = evidence.model_dump()
    except (TypeError, ValueError, RecursionError) as exc:
        problems.append(f"Invalid measurement envelope or timestamp: {str(exc)[:400] or type(exc).__name__}")
        return report
    target_matches = (evidence.repository.casefold(), evidence.number, evidence.head) == (
        policy.repository.casefold(), number, pr["head"]
    )
    if release_commit is None:
        target_matches = target_matches and (evidence.base, evidence.tested) == (pr["base"], pr["merge_commit"])
    if not target_matches:
        problems.append("Measurements refer to a different repository, PR, base, head, or tested merge commit.")
        return report
    if expected_run_url is not None and evidence.run_url != expected_run_url:
        problems.append("The latest measurement comes from a different CI run than the controller expected.")
        return report
    if release_commit is not None:
        report.update(base=evidence.base, tested=evidence.tested)
        if evidence.artifacts.get("artifact") != artifact_sha256:
            problems.append("Deployment artifact SHA-256 differs from the tested artifact or is absent.")
        if api.tree(policy.repository, release_commit) != api.tree(policy.repository, evidence.tested):
            problems.append("The merged source tree differs from the tree CI tested.")
    for name, rule in sorted(policy.rules.items()):
        observed = evidence.metrics.get(name)
        passed = observed is not None and (observed >= rule.value if rule.op == "min" else observed <= rule.value)
        report["metrics"].append({"name": name, "observed": observed, **rule.model_dump(), "passed": passed})
        if not passed:
            problems.append(f"Missing metric: {name}." if observed is None else f"Threshold failed: {name}.")
    if not problems:
        report["decision"] = "pass"
    return report


def review_body(report: dict) -> str:
    lines = [
        f"Measured release policy passed for head `{report['head']}`.",
        f"Base `{report['base']}`. Tested merge `{report['tested']}`.",
        f"Policy SHA-256 `{report['policy_sha256']}`.",
        f"Evidence from app {report['evidence']['app_id']} at {report['evidence']['completed_at']}. "
        f"[Check run {report['evidence']['id']}]({report['evidence']['url']})",
        "", "| Metric | Observed | Required |", "| --- | ---: | ---: |",
    ]
    for row in report["metrics"]:
        lines.append(f"| {row['name']} | {row['observed']} | {row['op']} {row['value']} |")
    return "\n".join(lines)


def decide(api, policy: Policy, number: int, *, approve=False, expected_merge=None, expected_run_url=None) -> dict:
    report = evaluate(api, policy, number, expected_merge, expected_run_url=expected_run_url)
    if not approve or report["decision"] != "pass":
        return report
    body = review_body(report)
    exists = api.already_approved(policy.repository, number, report["head"], body)
    # Refresh the PR and check run after the retry lookup. GitHub pins the review to the head.
    fresh = evaluate(api, policy, number, report["tested"], expected_run_url=expected_run_url)
    if fresh["decision"] != "pass":
        return fresh
    if fresh != report:
        fresh["decision"] = "block"
        fresh["reasons"].append("Evidence changed during approval. Retry with the current measurements.")
        return fresh
    # Check again: a maintainer can dismiss the approval during the refresh.
    if exists and api.already_approved(policy.repository, number, report["head"], body):
        return {**fresh, "approval": "already_approved"}
    api.approve(policy.repository, number, report["head"], body)
    return {**fresh, "approval": "submitted"}


def enforce(api, policy: Policy, number: int, expected_merge: str, expected_run_url: str | None = None,
            expected_head: str | None = None) -> dict:
    """Refresh the required status on the tested merge and on the measured PR head.

    Branch protection reads statuses on the PR head, so the head carries the same result.
    """
    targets = [expected_merge] + ([expected_head] if expected_head and expected_head != expected_merge else [])

    def status(state: str, description: str) -> None:
        for sha in targets:
            api.gate_status(policy.repository, sha, state, description[:140])

    status("pending", "Evaluating release measurements")
    try:
        result = evaluate(api, policy, number, expected_merge, expected_run_url=expected_run_url)
    except (ValueError, OSError, RecursionError):
        status("error", "Release evidence could not be verified")
        raise
    if expected_head is not None and result["head"] != expected_head:
        result["decision"] = "block"
        result["reasons"].append("The PR head differs from the head the controller measured.")
    passed = result["decision"] == "pass"
    status("success" if passed else "failure", "Release measurements passed" if passed else result["reasons"][0])
    return result
