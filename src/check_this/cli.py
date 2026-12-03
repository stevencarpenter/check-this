"""Command line and stdio entry points."""

import argparse
import json
import sys
from pathlib import Path

from . import server
from .llm import Reviewer
from .gate import Policy, decide, enforce, evaluate
from .github import GitHub
from .metrics import add_commands


def main() -> None:
    parser = argparse.ArgumentParser(description="Review code and evaluate verified PR release metrics.")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Local checkout for review tools")
    parser.add_argument("--policy", type=Path, help="Trusted operator policy for MCP gate and approval tools")
    parser.add_argument("--review-only", action="store_true",
                        help="Leave out check_mutations and review_local, for a checkout of untrusted changes")
    parser.add_argument("--reviewer", choices=["codex", "openai", "none"], default="codex",
                        help="Model backend for review_local: the Codex CLI, an OpenAI-compatible endpoint, or none")
    parser.add_argument("--reviewer-model", help="Model name. Codex defaults to its configured model.")
    parser.add_argument("--reviewer-effort", help="Reasoning effort, for example low, medium, high, or xhigh")
    parser.add_argument("--reviewer-url", default="https://openrouter.ai/api/v1",
                        help="Base URL of the OpenAI-compatible endpoint, for example http://localhost:11434/v1")
    parser.add_argument("--reviewer-key-env",
                        help="Environment variable that holds the endpoint API key. Defaults to OPENROUTER_API_KEY for OpenRouter only.")
    sub = parser.add_subparsers(dest="command")
    local = sub.add_parser("review-local", help="Review the changes since base with the model and print the findings")
    local.add_argument("--base", help="Commit to compare from. Defaults to the merge base with the upstream branch.")
    local.add_argument("--focus", help="A concern for the model to check")
    local.add_argument("--fail-on", choices=["critical", "major", "minor", "never"], default="major",
                       help="Exit 1 when a finding has this severity or higher")
    local.add_argument("paths", nargs="*", help="Git pathspecs that narrow the review")
    for name, help_text in [
        ("gate", "Evaluate measurements and print the decision"),
        ("enforce", "Refresh the required release status on the tested merge commit"),
        ("approve", "Evaluate measurements and submit a passing PR review"),
    ]:
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--pr", type=int, required=True)
        command.add_argument("--expect-merge", metavar="SHA", required=name == "enforce", help="Require this exact tested merge revision")
        command.add_argument("--expect-run-url", metavar="URL", required=name == "enforce",
                             help="Require evidence from this CI run, the attempt the controller started last")
        command.add_argument("--policy", type=Path, default=argparse.SUPPRESS, help="Trusted operator policy")
        if name == "enforce":
            command.add_argument("--expect-head", metavar="SHA",
                                 help="Measured PR head. The release status is also set on this commit.")
    release = sub.add_parser("release", help="Verify a merged revision and the exact artifact before deployment")
    release.add_argument("--policy", type=Path, default=argparse.SUPPRESS)
    release.add_argument("--pr", type=int, required=True)
    release.add_argument("--commit", required=True, help="Full deployed GitHub merge or squash commit SHA")
    release.add_argument("--artifact", required=True, type=Path, help="File from the tested CI run")
    release.add_argument("--expect-run-url", metavar="URL", required=True, help="Require evidence from the CI run that built the artifact")
    add_commands(sub)
    args = parser.parse_args()
    repo = args.repo.resolve()
    if not repo.is_dir():
        parser.error("--repo must name an existing directory")
    reviewer = Reviewer(args.reviewer, args.reviewer_model, args.reviewer_effort, args.reviewer_url, args.reviewer_key_env)
    try:
        if args.command == "review-local":
            raise SystemExit(review_local(repo, reviewer, args))
        if hasattr(args, "handler"):
            raise SystemExit(args.handler(args))
        if args.command is None:
            server(repo, args.policy.resolve() if args.policy else None, not args.review_only, reviewer).run()
            return
        if args.policy is None:
            parser.error(f"{args.command} requires --policy")
        api = GitHub(repo)
        policy = Policy.load(args.policy)
        if args.command == "release":
            from .metrics import file_sha256
            result = evaluate(api, policy, args.pr, release_commit=args.commit, artifact_sha256=file_sha256(args.artifact),
                              expected_run_url=args.expect_run_url)
        elif args.command == "enforce":
            result = enforce(api, policy, args.pr, args.expect_merge, args.expect_run_url, args.expect_head)
        else:
            result = decide(api, policy, args.pr, approve=args.command == "approve", expected_merge=args.expect_merge,
                            expected_run_url=args.expect_run_url)
    # RecursionError: deeply nested JSON. LookupError: unknown XML encoding.
    except (OSError, ValueError, RecursionError, LookupError) as exc:
        print(json.dumps({"decision": "error", "reason": str(exc)}, ensure_ascii=True), file=sys.stderr if args.command is None else sys.stdout)
        raise SystemExit(2) from None
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["decision"] == "pass" else 1)


def review_local(repo: Path, reviewer: Reviewer, args: argparse.Namespace) -> int:
    """Run one review in the foreground for a pre-push hook. Exit 0 pass, 1 findings, 2 error."""
    from .llm import SEVERITIES, ReviewJob, run_review
    from .mutation import git, resolve_base
    top = Path(git(repo, "rev-parse", "--show-toplevel").strip())
    if reviewer.backend == "none":
        raise ValueError("review-local needs --reviewer codex or --reviewer openai.")
    job = ReviewJob("cli", top, resolve_base(top, args.base), reviewer.backend)
    run_review(job, reviewer, args.paths or None, args.focus)
    report = job.report()
    print(json.dumps(report, indent=2))
    if job.status != "done" or report.get("dropped") or report.get("truncated"):
        return 2
    if args.fail_on == "never":
        return 0
    blocking = SEVERITIES[:SEVERITIES.index(args.fail_on) + 1]
    return 1 if any(f["severity"] in blocking for f in report["findings"]) else 0
