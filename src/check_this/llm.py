"""Model review of the changes a local branch adds, for feedback before a push."""

import atexit
import json
import shlex
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .mutation import (DIFF_OPTIONS, UNTRACKED_LIMIT, Jobs, added_lines, git, new_id, no_attributes, read_regular,
                       resolve_base, untracked)

Backend = Literal["codex", "openai", "none"]
SEVERITIES = ("critical", "major", "minor")
CATEGORIES = ("correctness", "security", "error-handling", "concurrency", "performance", "compatibility", "tests",
              "maintainability")
CONFIDENCE = ("high", "medium", "low")
PROMPT_LIMIT = 600_000
REQUESTS = ThreadPoolExecutor(4, thread_name_prefix="check-this-review")
CODEX: set[subprocess.Popen[str]] = set()
REVIEW_TIMEOUT = 45 * 60

FINDING = {
    "type": "object", "additionalProperties": False,
    "required": ["file", "line", "severity", "category", "title", "explanation", "suggestion", "confidence"],
    "properties": {
        "file": {"type": "string", "description": "Path relative to the repository root"},
        "line": {"type": "integer", "description": "Line number in the new version of the file"},
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "title": {"type": "string"},
        "explanation": {"type": "string", "description": "Trigger, effect, and the evidence for both"},
        "suggestion": {"type": "string", "description": "Minimal fix"},
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
    },
}
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["summary", "findings", "not_checked"],
    "properties": {
        "summary": {"type": "string", "description": "What the change does, in at most 3 sentences"},
        "findings": {"type": "array", "items": FINDING},
        "not_checked": {"type": "string", "description": "Files or behavior the review could not verify"},
    },
}

INSTRUCTIONS = """You review a local change before its author pushes it. Report only defects that the change
introduces or exposes: wrong behavior, unhandled errors, security weaknesses, races, resource leaks, broken
compatibility, and changed behavior that no test checks. Do not report style, naming, formatting, or
preferences. Each finding needs a concrete trigger and effect. Read the surrounding code, the callers, and the
tests before you report a finding, and drop a finding that the code already handles. Use severity critical for
data loss, security, or crashes in normal use, major for wrong behavior in a realistic case, and minor for the
rest. Give the path relative to the repository root and the line number in the new version of the file. If
there are no defects, return an empty findings list. Return only the JSON object that the schema describes."""


@dataclass
class Reviewer:
    """The model backend that the operator selects when the server starts."""

    backend: Backend = "codex"
    model: str | None = None
    effort: str | None = None
    url: str = "https://openrouter.ai/api/v1"
    key_env: str | None = None
    timeout: int = REVIEW_TIMEOUT


def change_text(repo: Path, base: str, paths: list[str] | None) -> tuple[str, bool]:
    """The diff since base with wide context, then each untracked text file. Returns the text and whether it is cut."""
    spec = paths or ["."]
    text = git(repo, no_attributes(repo), "diff", "-U25", *DIFF_OPTIONS, base, "--", *spec)
    for name in untracked(repo, spec):
        if len(text) > PROMPT_LIMIT:
            break
        content = read_regular(repo / name, UNTRACKED_LIMIT)
        text += (f"\nNew untracked file {name}:\n{content}" if content is not None else
                 f"\nNew untracked file {name} is a symlink, binary, or larger than {UNTRACKED_LIMIT} bytes.")
    return text[:PROMPT_LIMIT], len(text) > PROMPT_LIMIT


def prompt(base: str, paths: list[str] | None, focus: str | None) -> str:
    spec = " -- " + " ".join(shlex.quote(p) for p in paths) if paths else ""
    scope = " Review only the paths in that pathspec, and do not read changes outside it." if paths else ""
    extra = f"\nThe author asks you to check this in particular: {focus}" if focus else ""
    return (f"{INSTRUCTIONS}\n\nReview the changes in this Git repository since commit {base}. They include the "
            f"commits on this branch, staged and unstaged changes, and untracked files. Run "
            f"`git diff --no-textconv {base}{spec}` and `git status --porcelain{spec}`, and read each untracked "
            f"regular file.{scope}{extra}")


def valid(item: Any) -> bool:
    """Whether a finding has every schema field with the right type and an allowed value."""
    if not isinstance(item, dict):
        return False
    for key, rule in FINDING["properties"].items():
        value = item.get(key)
        if rule["type"] == "integer":
            if type(value) is not int or value < 1:
                return False
        elif not isinstance(value, str) or ("enum" in rule and value not in rule["enum"]):
            return False
    return True


def parse(text: str) -> dict[str, Any]:
    """Read the model's JSON object. Accept a fenced block, and drop malformed findings."""
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"The model returned no JSON object: {text[:300]!r}")
    data = json.loads(body[start:end + 1])
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ValueError("The model's JSON has no findings list.")
    findings, dropped = [], 0
    for item in data["findings"]:
        if valid(item):
            findings.append({key: item[key] for key in FINDING["properties"]})
        else:
            dropped += 1
    return {"summary": str(data.get("summary", "")), "findings": findings,
            "not_checked": str(data.get("not_checked", "")), "dropped": dropped}


@dataclass
class ReviewJob:
    id: str
    repo: Path
    base: str
    backend: str
    kind: str = "review"
    status: str = "running"
    phase: str = "starting"
    started: float = field(default_factory=time.time)
    error: str | None = None
    truncated: bool = False
    result: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)

    def report(self) -> dict[str, Any]:
        report: dict[str, Any] = {"job": self.id, "kind": self.kind, "status": self.status, "phase": self.phase,
                                  "base": self.base, "backend": self.backend,
                                  "seconds": round(time.time() - self.started), "truncated": self.truncated,
                                  "notes": self.notes}
        if self.result is not None:
            report |= self.result
        if self.error:
            report["error"] = self.error
        return report


def stop(process: subprocess.Popen[str]) -> None:
    """End the Codex process group: SIGTERM, then SIGKILL after 10 seconds."""
    if process.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


@atexit.register
def stop_all() -> None:
    """Stop running Codex reviews when the server exits, because each runs in its own process session."""
    for process in list(CODEX):
        stop(process)


def run_codex(job: ReviewJob, reviewer: Reviewer, text: str) -> str:
    executable = shutil.which("codex")
    if not executable:
        raise ValueError("codex is not on the server PATH. Install the Codex CLI or start the server with another --reviewer.")
    with tempfile.TemporaryDirectory(prefix="check-this-review-") as scratch:
        schema, answer, log = Path(scratch, "schema.json"), Path(scratch, "answer.json"), Path(scratch, "log")
        schema.write_text(json.dumps(SCHEMA))
        command = [executable, "exec", "--ephemeral", "--sandbox", "read-only", "-c", 'approval_policy="never"',
                   "--cd", str(job.repo), "--output-schema", str(schema), "--output-last-message", str(answer)]
        if reviewer.model:
            command += ["--model", reviewer.model]
        if reviewer.effort:
            command += ["-c", f'model_reasoning_effort="{reviewer.effort}"']
        with open(log, "w") as out:
            process = subprocess.Popen([*command, "-"], stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT,
                                       text=True, start_new_session=True)
            CODEX.add(process)
            try:
                assert process.stdin
                process.stdin.write(text)
                process.stdin.close()
                deadline = time.time() + reviewer.timeout
                while process.poll() is None:
                    if job.cancel.is_set():
                        return ""
                    if time.time() > deadline:
                        raise ValueError(f"codex did not finish in {reviewer.timeout} seconds.")
                    time.sleep(0.5)
            finally:
                stop(process)
                CODEX.discard(process)
        if process.returncode or not answer.exists():
            raise ValueError(f"codex exited with {process.returncode}: {log.read_text()[-1500:]}")
        return answer.read_text()


class Cancelled(Exception):
    """The caller cancelled the job."""


def run_openai(job: ReviewJob, reviewer: Reviewer, paths: list[str] | None, focus: str | None) -> str:
    if not reviewer.model:
        raise ValueError("The openai backend needs --reviewer-model.")
    diff, cut = change_text(job.repo, job.base, paths)
    if cut:
        job.truncated = True
        job.notes.append(f"The change is longer than {PROMPT_LIMIT} characters. The model saw the first part. Pass paths to narrow.")
    extra = f"\nThe author asks you to check this in particular: {focus}" if focus else ""
    body: dict[str, Any] = {
        "model": reviewer.model,
        "messages": [{"role": "system", "content": INSTRUCTIONS},
                     {"role": "user", "content": f"Review this change. The diff has 25 lines of context.{extra}\n\n{diff}"}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "review", "strict": True, "schema": SCHEMA}},
    }
    if reviewer.effort:
        body["reasoning_effort"] = reviewer.effort
    # The OpenRouter key goes only to OpenRouter. Another endpoint needs an explicit --reviewer-key-env.
    parts = urllib.parse.urlsplit(reviewer.url)
    key_env = reviewer.key_env or (
        "OPENROUTER_API_KEY" if parts.scheme == "https" and parts.hostname == "openrouter.ai" else None)
    key = os.environ.get(key_env) if key_env else None

    def post(payload: dict[str, Any]) -> dict[str, Any]:
        if job.cancel.is_set():
            raise Cancelled
        request = urllib.request.Request(reviewer.url.rstrip("/") + "/chat/completions",
                                         data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        if key:
            # An unredirected header is not copied to a redirect target.
            request.add_unredirected_header("Authorization", f"Bearer {key}")
        def fetch() -> dict[str, Any]:
            with urllib.request.urlopen(request, timeout=reviewer.timeout) as response:
                return json.load(response)

        # The request runs in its own thread so that cancel ends the job at once. The thread ends at its timeout.
        future = REQUESTS.submit(fetch)
        while True:
            try:
                return future.result(timeout=0.5)
            except FutureTimeout:
                if job.cancel.is_set():
                    raise Cancelled from None

    try:
        reply = post(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:500]
        exc.close()
        if exc.code != 400:
            raise ValueError(f"The model endpoint returned HTTP {exc.code}: {detail!r}") from None
        # Some local servers do not support structured output. The instructions still ask for JSON.
        job.notes.append("The endpoint rejected structured output, so the request was sent again without it.")
        fallback = {k: v for k, v in body.items() if k != "response_format"}
        fallback["messages"] = [{"role": "system", "content": f"{INSTRUCTIONS}\nThe JSON schema:\n{json.dumps(SCHEMA)}"},
                                body["messages"][1]]
        reply = post(fallback)
    except urllib.error.URLError as exc:
        raise ValueError(f"The model endpoint is unreachable: {exc.reason}") from None
    try:
        return reply["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise ValueError(f"Unexpected reply from the model endpoint: {str(reply)[:500]}") from None


def run_review(job: ReviewJob, reviewer: Reviewer, paths: list[str] | None, focus: str | None) -> None:
    try:
        job.phase = "reviewing"
        added = added_lines(job.repo, job.base, paths)
        spec = paths or ["."]
        if not git(job.repo, "diff", "--name-only", "--no-textconv", job.base, "--", *spec).strip() and not untracked(job.repo, spec):
            job.result = {"summary": "No changes since base.", "findings": [], "not_checked": "", "dropped": 0}
            job.status, job.phase = "done", ""
            return
        if reviewer.backend == "codex":
            text = run_codex(job, reviewer, prompt(job.base, paths, focus))
        else:
            text = run_openai(job, reviewer, paths, focus)
        if job.cancel.is_set():
            job.status, job.phase = "cancelled", ""
            return
        result = parse(text)
        if result["dropped"]:
            job.notes.append(f"Dropped {result['dropped']} findings that do not match the schema.")
        for finding in result["findings"]:
            finding["on_changed_line"] = finding["line"] in added.get(finding["file"], ())
        result["findings"].sort(key=lambda f: (SEVERITIES.index(f["severity"]), not f["on_changed_line"]))
        job.result = result
        job.status, job.phase = "done", ""
    except Cancelled:
        job.status, job.phase = "cancelled", ""
    except Exception as exc:  # The job reports every failure to the caller.
        job.status, job.phase = "error", ""
        job.error = str(exc)[:2000]


def start_review(jobs: Jobs, reviewer: Reviewer, repo: Path, base: str | None, paths: list[str] | None,
                 focus: str | None) -> dict[str, Any]:
    if reviewer.backend == "none":
        raise ValueError("The server has no reviewer. Start it with --reviewer codex or --reviewer openai.")
    resolved = resolve_base(repo, base)
    job = ReviewJob(new_id(), repo, resolved, reviewer.backend)
    jobs.launch(job, run_review, reviewer, paths, focus)
    return {"job": job.id, "base": resolved, "backend": reviewer.backend, "model": reviewer.model}
