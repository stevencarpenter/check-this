"""GitHub evidence and commit-bound pull request reviews."""

import base64
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from . import run
from .gate import SHA, strict_json


def _repository(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+", name):
        raise ValueError("Supply the GitHub repository as OWNER/REPO.")
    if name.split("/")[1] in {".", ".."}:
        raise ValueError("Invalid GitHub repository name.")
    return name


def _number(number: int) -> int:
    if type(number) is not int or number < 1:
        raise ValueError("Supply a positive pull request number.")
    return number


def _sha(value: object) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Expected a full GitHub commit SHA.")
    return value


class GitHub:
    def __init__(self, repo_dir: Path):
        self.repo_dir = repo_dir

    def _api(self, *args: str, select: str) -> dict:
        encoded = run(self.repo_dir, "gh-axi", "api", *args, "--hostname", "github.com",
                      "--full", "--jq", f"({select}) | @json | @base64")
        try:
            return strict_json(base64.b64decode(encoded.strip(), validate=True).decode("utf-8"))
        except (ValueError, RecursionError) as error:
            raise ValueError("GitHub returned incomplete or invalid JSON evidence.") from error

    def pull(self, repository: str, number: int) -> dict:
        path = f"/repos/{_repository(repository)}/pulls/{_number(number)}"
        pr = self._api(path, select="""{repository:.base.repo.full_name,number,branch:.base.ref,
          head:.head.sha,base:.base.sha,state,draft,merged,mergeable,merge_commit:.merge_commit_sha}""")
        if not isinstance(pr, dict) or str(pr.get("repository")).casefold() != repository.casefold():
            raise ValueError("GitHub returned a different PR repository.")
        if type(pr.get("number")) is not int or pr["number"] != number:
            raise ValueError("GitHub returned a different PR number.")
        _sha(pr.get("head"))
        _sha(pr.get("base"))
        if pr.get("merge_commit") is not None:
            _sha(pr["merge_commit"])
        if not isinstance(pr.get("branch"), str) or not pr["branch"]:
            raise ValueError("Missing PR target branch.")
        if pr.get("state") not in ("open", "closed") or type(pr.get("draft")) is not bool:
            raise ValueError("Invalid PR state.")
        if type(pr.get("merged")) is not bool:
            raise ValueError("Invalid PR merged state.")
        if pr.get("mergeable") is not None and type(pr["mergeable"]) is not bool:
            raise ValueError("Invalid PR merge status.")
        return pr

    def tree(self, repository: str, sha: str) -> str:
        endpoint = f"/repos/{_repository(repository)}/git/commits/{_sha(sha)}"
        commit = self._api(endpoint, select="{sha,tree:.tree.sha}")
        if commit.get("sha") != sha:
            raise ValueError("GitHub returned a different Git commit.")
        return _sha(commit.get("tree"))

    def runs(self, repository: str, head: str, name: str, app_id: int | None = None) -> list[dict]:
        if not name:
            raise ValueError("Supply the exact check name.")
        if app_id is not None and (type(app_id) is not int or app_id < 1):
            raise ValueError("Supply a positive GitHub App ID.")
        # List every attempt. The caller selects the newest attempt itself instead of relying on
        # filter=latest, which orders by completion and can hide a newer unfinished attempt.
        # Filter by App so that a same-name check from another App cannot appear.
        runs: list = []
        total = None
        for number in range(1, 11):
            query = urlencode({"check_name": name, "filter": "all", "per_page": 100, "page": number,
                               **({"app_id": app_id} if app_id is not None else {})})
            path = f"/repos/{_repository(repository)}/commits/{_sha(head)}/check-runs?{query}"
            page = self._api(path, select="""{total_count,runs:[.check_runs[]|
              {id,name,app_id:.app.id,head_sha,external_id,status,conclusion,completed_at,
               summary:.output.summary,html_url}]}""")
            if not isinstance(page, dict) or not isinstance(page.get("runs"), list):
                raise ValueError("GitHub did not return a check-run list.")
            if type(page.get("total_count")) is not int or total not in (None, page["total_count"]):
                raise ValueError("GitHub returned an incomplete check-run list.")
            total = page["total_count"]
            runs.extend(page["runs"])
            if len(runs) >= total or not page["runs"]:
                break
        if len(runs) != total or len({check.get("id") if isinstance(check, dict) else None for check in runs}) != total:
            raise ValueError("GitHub returned an incomplete check-run list.")
        for check in runs:
            if not isinstance(check, dict) or check.get("head_sha") != head or check.get("name") != name:
                raise ValueError("GitHub returned a check for a different commit or name.")
            if check.get("external_id") is not None and not isinstance(check["external_id"], str):
                raise ValueError("GitHub returned a check with an invalid external ID.")
            if type(check.get("app_id")) is not int or type(check.get("id")) is not int:
                raise ValueError("GitHub returned a check without a valid App or run ID.")
            if app_id is not None and check["app_id"] != app_id:
                raise ValueError("GitHub returned a check from a different App.")
        return runs

    def already_approved(self, repository: str, number: int, head: str, body: str) -> bool:
        owner, repo = _repository(repository).split("/")
        _sha(head)
        query = """query($owner:String!, $repo:String!, $number:Int!){
          repository(owner:$owner,name:$repo){pullRequest(number:$number){
            viewerLatestReview{state body commit{oid}}}}}"""
        data = self._api("POST", "graphql", "--raw-field", f"query={query}",
                         "--raw-field", f"owner={owner}", "--raw-field", f"repo={repo}",
                         "--field", f"number={_number(number)}", select=".")
        try:
            if data.get("errors"):
                raise ValueError("GitHub could not confirm the authenticated review state.")
            review = data["data"]["repository"]["pullRequest"]["viewerLatestReview"]
            return (review is not None and review["state"] == "APPROVED"
                    and review["commit"]["oid"] == head and review["body"] == body)
        except (AttributeError, KeyError, TypeError) as error:
            raise ValueError("GitHub returned incomplete review state.") from error

    def approve(self, repository: str, number: int, head: str, body: str) -> None:
        _repository(repository)
        _number(number)
        _sha(head)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "review.md"
            path.write_bytes(body.encode("utf-8"))
            run(self.repo_dir, "gh-axi", "pr", "review", str(number), "-R", repository,
                "--hostname", "github.com", "--approve", "--match-head-commit", head,
                "--body-file", str(path))

    def gate_status(self, repository: str, tested: str, state: str, description: str) -> None:
        endpoint = f"/repos/{_repository(repository)}/statuses/{_sha(tested)}"
        if state not in ("pending", "success", "failure", "error"):
            raise ValueError("Unknown GitHub commit status.")
        payload = {"state": state, "context": "check-this/release", "description": description[:140]}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            result = self._api("POST", endpoint, "--input", str(path), select="{state,context,description}")
        if result != payload:
            raise ValueError("GitHub did not confirm the requested release status.")
