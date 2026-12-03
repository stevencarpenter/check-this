"""Mutation testing of the lines a local change adds, for checks before a push."""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue
from typing import Any, Iterator

HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
TEST_FILE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)")
MAX_MUTANTS = 2000
SURVIVOR_LIMIT = 200

SWAP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq,
        ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
BINARY = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.FloorDiv: ast.Mult, ast.Div: ast.Mult,
          ast.Mod: ast.FloorDiv, ast.BitOr: ast.BitAnd, ast.BitAnd: ast.BitOr, ast.LShift: ast.RShift,
          ast.RShift: ast.LShift}
DELETABLE = (ast.Expr, ast.Assign, ast.AugAssign, ast.Raise, ast.Continue, ast.Break, ast.Return)
SKIPPED_FIELDS = {"annotation", "returns", "type_comment", "type_params"}


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=repo, capture_output=True, text=True)
    if done.returncode:
        raise ValueError(f"git {args[0]} failed: {done.stderr.strip()[:400]}")
    return done.stdout


def default_base(repo: Path) -> str:
    """The merge base with the upstream branch, or with the remote default branch."""
    for ref in ("@{upstream}", "origin/HEAD", "origin/main", "origin/master"):
        try:
            return git(repo, "merge-base", "HEAD", ref).strip()
        except ValueError:
            continue
    raise ValueError("No upstream or origin default branch. Pass base.")


def changed_lines(repo: Path, base: str, paths: list[str] | None = None) -> dict[str, set[int]]:
    """Lines added since base in tracked Python files, including uncommitted changes, plus untracked files."""
    spec = paths or ["*.py"]
    diff = git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", "--diff-filter=AM", base, "--", *spec)
    changed: dict[str, set[int]] = {}
    for part in re.split(r"^diff --git ", diff, flags=re.MULTILINE)[1:]:
        match = re.search(r"^\+\+\+ b/(.+)$", part, re.MULTILINE)
        if not match:
            continue
        lines = changed.setdefault(match[1], set())
        for hunk in HUNK.finditer(part):
            start, count = int(hunk[1]), int(hunk[2] if hunk[2] is not None else 1)
            lines.update(range(start, start + count))
    for name in git(repo, "ls-files", "--others", "--exclude-standard", "--", *spec).splitlines():
        text = (repo / name).read_text(errors="replace")
        changed[name] = set(range(1, text.count("\n") + 2))
    return {name: lines for name, lines in changed.items()
            if name.endswith(".py") and lines and not TEST_FILE.search(name)}


@dataclass
class Point:
    index: int
    line: int
    description: str


def _children(node: ast.AST) -> Iterator[tuple[ast.AST, str, int | None, ast.AST]]:
    for name, value in ast.iter_fields(node):
        if name in SKIPPED_FIELDS:
            continue
        if isinstance(value, list):
            for position, item in enumerate(value):
                if isinstance(item, ast.AST):
                    yield node, name, position, item
        elif isinstance(value, ast.AST):
            yield node, name, None, value


def _docstring(parent: ast.AST, name: str, position: int | None, node: ast.AST) -> bool:
    return (name == "body" and position == 0 and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str))


def _options(node: ast.AST) -> list[tuple[str, Any]]:
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in SWAP:
        op = type(node.ops[0])
        return [(f"{op.__name__} -> {SWAP[op].__name__}", lambda n: setattr(n, "ops", [SWAP[op]()]))]
    if isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in BINARY:
        op = type(node.op)
        return [(f"{op.__name__} -> {BINARY[op].__name__}", lambda n: setattr(n, "op", BINARY[op]()))]
    if isinstance(node, ast.BoolOp):
        other = ast.Or if isinstance(node.op, ast.And) else ast.And
        return [(f"{type(node.op).__name__} -> {other.__name__}", lambda n: setattr(n, "op", other()))]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return [("drop not", "unwrap")]
    if isinstance(node, ast.Constant) and type(node.value) is bool:
        return [(f"{node.value} -> {not node.value}", lambda n: setattr(n, "value", not n.value))]
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return [(f"{node.value} -> {node.value + 1}", lambda n: setattr(n, "value", n.value + 1))]
    return []


def _walk(tree: ast.AST, lines: set[int], target: int) -> list[Point]:
    """List the mutation points on the given lines. Apply the one at index target in place."""
    points: list[Point] = []

    def visit(parent: ast.AST, name: str, position: int | None, node: ast.AST) -> None:
        if _docstring(parent, name, position, node):
            return
        for child in list(_children(node)):
            visit(*child)
        line = getattr(node, "lineno", None)
        if line not in lines:
            return
        options = _options(node)
        if isinstance(node, DELETABLE) and position is not None:
            options.append((f"delete {type(node).__name__.lower()}", "delete"))
        for description, apply in options:
            points.append(Point(len(points), line, description))
            if points[-1].index != target:
                continue
            if apply == "delete":
                getattr(parent, name)[position] = ast.Pass()
            elif apply == "unwrap":
                replacement = node.operand  # type: ignore[attr-defined]
                if position is None:
                    setattr(parent, name, replacement)
                else:
                    getattr(parent, name)[position] = replacement
            else:
                apply(node)

    for child in list(_children(tree)):
        visit(*child)
    return points


def mutation_points(source: str, lines: set[int]) -> list[Point]:
    return _walk(ast.parse(source), lines, -1)


def mutate(source: str, lines: set[int], index: int) -> str:
    tree = ast.parse(source)
    _walk(tree, lines, index)
    return ast.unparse(ast.fix_missing_locations(tree))


def enclosing(source: str) -> dict[int, str]:
    """Map each line to the innermost function or class that contains it."""
    names: dict[int, tuple[int, str]] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                if line not in names or names[line][0] < node.lineno:
                    names[line] = (node.lineno, node.name)
    return {line: name for line, (_, name) in names.items()}


@dataclass
class Runner:
    """How to run one or more tests of a Python project in a copy of its tree."""
    python: str
    kind: str  # "pytest" or "unittest"
    start: str = "tests"

    @classmethod
    def detect(cls, repo: Path, python: str | None = None, kind: str | None = None) -> "Runner":
        if python is None:
            venv = repo / ".venv" / "bin" / "python"
            python = str(venv) if venv.exists() else sys.executable
        if kind is None:
            pyproject = repo / "pyproject.toml"
            configured = (repo / "pytest.ini").exists() or (repo / "conftest.py").exists() or (
                pyproject.exists() and "[tool.pytest" in pyproject.read_text(errors="replace"))
            has_pytest = subprocess.run([python, "-c", "import pytest"], capture_output=True).returncode == 0
            kind = "pytest" if configured and has_pytest else "unittest"
        start = "tests" if (repo / "tests").is_dir() else "."
        return cls(python, kind, start)

    def env(self, root: Path) -> dict[str, str]:
        paths = [str(root / "src")] if (root / "src").is_dir() else []
        if self.kind == "unittest":
            paths.append(str(root / self.start))
        paths.append(str(root))
        old = os.environ.get("PYTHONPATH")
        return dict(os.environ, PYTHONPATH=os.pathsep.join(paths + ([old] if old else [])),
                    PYTHONDONTWRITEBYTECODE="1")

    def collect(self, root: Path) -> list[str]:
        if self.kind == "pytest":
            done = subprocess.run([self.python, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
                                  cwd=root, capture_output=True, text=True, env=self.env(root))
            return [line for line in done.stdout.splitlines() if "::" in line]
        script = ("import json, sys, unittest\n"
                  "def flat(s):\n"
                  "    for t in s:\n"
                  "        yield from flat(t) if isinstance(t, unittest.TestSuite) else [t.id()]\n"
                  "print(json.dumps(list(flat(unittest.defaultTestLoader.discover(sys.argv[1])))))\n")
        done = subprocess.run([self.python, "-c", script, self.start], cwd=root, capture_output=True, text=True,
                              env=self.env(root))
        if done.returncode:
            raise ValueError(f"Test discovery failed: {done.stderr.strip()[-600:]}")
        return [test for test in json.loads(done.stdout) if not test.startswith("unittest.loader.")]

    def command(self, tests: list[str]) -> list[str]:
        if self.kind == "pytest":
            return [self.python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests]
        return [self.python, "-m", "unittest", "-f", *tests]


def copy_tree(repo: Path, destination: Path) -> None:
    """Copy tracked and untracked files that Git does not ignore, as they are in the worktree."""
    names = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    for name in filter(None, names):
        source = repo / name
        if not source.is_file() and not source.is_symlink():
            continue
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            target.symlink_to(os.readlink(source))
        else:
            shutil.copy2(source, target)


@dataclass
class Job:
    id: str
    repo: Path
    base: str
    status: str = "starting"
    phase: str = ""
    total: int = 0
    done: int = 0
    started: float = field(default_factory=time.time)
    error: str | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)

    def report(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for result in self.results:
            counts[result["status"]] = counts.get(result["status"], 0) + 1
        covered = sum(v for k, v in counts.items() if k != "no coverage")
        killed = sum(v for k, v in counts.items() if k.startswith("killed"))
        survivors = [r for r in self.results if r["status"] == "survived"]
        uncovered: dict[str, list[int]] = {}
        for result in self.results:
            if result["status"] == "no coverage":
                lines = uncovered.setdefault(result["file"], [])
                if result["line"] not in lines:
                    lines.append(result["line"])
        report: dict[str, Any] = {
            "job": self.id, "status": self.status, "phase": self.phase, "base": self.base,
            "progress": f"{self.done}/{self.total}", "seconds": round(time.time() - self.started),
            "counts": counts,
            "score": round(killed / covered, 3) if covered else None,
            "survivors": survivors[:SURVIVOR_LIMIT],
            "survivors_omitted": max(0, len(survivors) - SURVIVOR_LIMIT),
            "uncovered_lines": {name: sorted(lines) for name, lines in uncovered.items()},
            "notes": self.notes,
        }
        if self.error:
            report["error"] = self.error
        return report


def run_job(job: Job, paths: list[str] | None, workers: int, runner: Runner, max_mutants: int) -> None:
    scratch = Path(tempfile.mkdtemp(prefix="check-this-mutation-"))
    try:
        job.phase = "planning"
        changed = changed_lines(job.repo, job.base, paths)
        sources = {name: (job.repo / name).read_text() for name in changed}
        plans = []
        for name, lines in changed.items():
            try:
                points = mutation_points(sources[name], lines)
            except SyntaxError as exc:
                job.notes.append(f"Skipped {name}: {exc.msg} at line {exc.lineno}.")
                continue
            names = enclosing(sources[name])
            plans += [(name, point, names.get(point.line, "<module>")) for point in points]
        if len(plans) > max_mutants:
            job.notes.append(f"Planned {len(plans)} mutants. Ran the first {max_mutants}. Pass paths to narrow.")
            plans = plans[:max_mutants]
        job.total = len(plans)
        if not plans:
            job.status = "done"
            job.phase = "no mutable changed lines"
            return

        job.phase = "copying"
        copies = [scratch / f"w{i}" for i in range(workers)]
        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(lambda copy: copy_tree(job.repo, copy), copies))
        tests = runner.collect(copies[0])
        if not tests:
            raise ValueError("No tests found.")

        job.phase = "mapping lines to tests"
        line_tests, seconds = map_tests(runner, copies, tests, changed, job)
        failing = [test for test, secs in seconds.items() if secs is None]
        if failing:
            raise ValueError(f"{len(failing)} tests fail before mutation, for example {failing[0]}. Fix them first.")

        job.phase = "running mutants"
        free: Queue[Path] = Queue()
        for copy in copies:
            free.put(copy)

        def attempt(plan: tuple[str, Point, str]) -> dict[str, Any]:
            name, point, function = plan
            selected = sorted(line_tests.get((name, point.line), ()))
            result = {"file": name, "line": point.line, "function": function, "mutation": point.description,
                      "code": sources[name].splitlines()[point.line - 1].strip()[:160], "tests": len(selected)}
            if job.cancel.is_set():
                return result | {"status": "cancelled"}
            if not selected:
                job.done += 1
                return result | {"status": "no coverage"}
            copy = free.get()
            try:
                (copy / name).write_text(mutate(sources[name], changed[name], point.index))
                limit = 10 + 3 * sum(seconds[test] or 0 for test in selected)
                try:
                    done = subprocess.run(runner.command(selected), cwd=copy, capture_output=True, text=True,
                                          timeout=limit, env=runner.env(copy))
                    status = "killed" if done.returncode else "survived"
                except subprocess.TimeoutExpired:
                    status = "killed (timeout)"
                return result | {"status": status}
            finally:
                (copy / name).write_text(sources[name])
                free.put(copy)
                job.done += 1

        with ThreadPoolExecutor(workers) as pool:
            job.results = [r for r in pool.map(attempt, plans) if r.get("status") != "cancelled"]
        job.status = "cancelled" if job.cancel.is_set() else "done"
        job.phase = ""
    except Exception as exc:  # The job reports every failure to the caller.
        job.status = "error"
        job.error = str(exc)[:2000]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def map_tests(runner: Runner, copies: list[Path], tests: list[str], changed: dict[str, set[int]],
              job: Job) -> tuple[dict[tuple[str, int], set[str]], dict[str, float | None]]:
    """Run each test once under coverage. Subprocesses are measured too, so tests of a server count."""
    has_coverage = subprocess.run([runner.python, "-c", "import coverage"], capture_output=True).returncode == 0
    line_tests: dict[tuple[str, int], set[str]] = {}
    seconds: dict[str, float | None] = {}
    free: Queue[Path] = Queue()
    for copy in copies:
        free.put(copy)
    if not has_coverage:
        job.notes.append("coverage is not installed in the test environment, so each mutant runs every test.")

    def one(test: str) -> None:
        copy = free.get()
        try:
            data = copy / ".check-this-coverage"
            shutil.rmtree(data, ignore_errors=True)
            data.mkdir()
            rc = data / "rc"
            rc.write_text("[run]\nparallel = true\nrelative_files = true\npatch = subprocess\n"
                          f"data_file = {data / 'cov'}\ninclude =\n" + "".join(f"    {copy / name}\n" for name in changed))
            command = runner.command([test])
            if has_coverage:
                command = [runner.python, "-m", "coverage", "run", "--rcfile", str(rc), *command[1:]]
            started = time.time()
            done = subprocess.run(command, cwd=copy, capture_output=True, text=True, env=runner.env(copy) | {
                "COVERAGE_RCFILE": str(rc)})
            seconds[test] = time.time() - started if done.returncode == 0 else None
            if not has_coverage or done.returncode:
                return
            subprocess.run([runner.python, "-m", "coverage", "combine", "--rcfile", str(rc), "-q"], cwd=copy,
                           capture_output=True, env=runner.env(copy) | {"COVERAGE_RCFILE": str(rc)})
            report = data / "cov.json"
            subprocess.run([runner.python, "-m", "coverage", "json", "--rcfile", str(rc), "-q", "-o", str(report)],
                           cwd=copy, capture_output=True, env=runner.env(copy) | {"COVERAGE_RCFILE": str(rc)})
            if report.exists():
                for path, info in json.loads(report.read_text())["files"].items():
                    name = Path(path).resolve().relative_to(copy.resolve()).as_posix() if os.path.isabs(path) else path
                    for line in info["executed_lines"]:
                        if line in changed.get(name, ()):
                            line_tests.setdefault((name, line), set()).add(test)
        finally:
            free.put(copy)

    with ThreadPoolExecutor(len(copies)) as pool:
        list(pool.map(one, tests))
    if not has_coverage:
        line_tests = {(name, line): set(tests) for name, lines in changed.items() for line in lines}
    return line_tests, seconds


class Jobs:
    """Mutation jobs that run in background threads of the MCP server."""

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def start(self, repo: Path, base: str | None, paths: list[str] | None, workers: int | None,
              python: str | None, runner: str | None, max_mutants: int) -> dict[str, Any]:
        with self.lock:
            if any(job.status in ("starting", "running") and job.repo == repo for job in self.jobs.values()):
                raise ValueError("A mutation job is already running for this repository. Check or cancel it.")
            resolved = git(repo, "rev-parse", "--verify", f"{base}^{{commit}}").strip() if base else default_base(repo)
            job = Job(uuid.uuid4().hex[:12], repo, resolved, status="running")
            self.jobs[job.id] = job
        test_runner = Runner.detect(repo, python, runner)
        count = workers or max(1, min(16, (os.cpu_count() or 2) - 2))
        threading.Thread(target=run_job, args=(job, paths, count, test_runner, max_mutants), daemon=True).start()
        return {"job": job.id, "base": resolved, "runner": test_runner.kind, "python": test_runner.python,
                "workers": count}

    def get(self, job_id: str) -> Job:
        with self.lock:
            if job_id not in self.jobs:
                raise ValueError("Unknown mutation job.")
            return self.jobs[job_id]
