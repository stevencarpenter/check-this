"""Collect numeric evidence from trusted CI and publish it to a pull request head."""

import argparse
import hashlib
import json
import posixpath
import re
from array import array
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.parsers import expat

from . import run
from .gate import attempt_id, strict_json
from .github import GitHub, _number, _repository, _sha

REPORT_LIMIT = 32 * 1024 * 1024
INTEGER_LIMIT = 2**53 - 1
MAX_XML_DEPTH = 64
MAX_XML_ELEMENTS = 2_000_000


# Each JUnit result element, with the testcase status values producers write for it.
# GoogleTest writes disabled tests as status="notrun" result="suppressed" with no result element.
# CTest writes status="fail" with <failure>, "notrun" with <skipped>, and "disabled" with no result element.
_OUTCOMES = {
    "passed": {"run", "passed"},
    "failure": {"run", "failure", "fail", "failed"},
    "error": {"run", "error"},
    "skipped": {"run", "skipped", "notrun", "disabled"},
    "disabled": {"disabled", "notrun"},
}
_TOTALS = {"failure": "failures", "error": "errors", "skipped": "skipped", "disabled": "disabled"}
_SEVERITY = ("error", "failure", "skipped")
_COUNTS = ("tests", "passed", "failures", "errors", "skipped", "disabled")
_CLASS = ["coverage", "packages", "package", "classes", "class"]


def _read(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError(f"Expected a regular file for {path}.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} exceeds the {limit}-byte limit.")
    return data


class _Prolog(Exception):
    """Stops the prolog scan at the first element."""


def _reject_dtd(*_args) -> None:
    raise ValueError("CI reports must omit XML DTDs and internal DTD subsets.")


def _doctype_span(data: bytes, doctype_root: str | None) -> tuple[int, int] | None:
    """Return the byte span of an accepted DTD declaration, which expat never fetches.

    Accept only an external declaration for doctype_root. The scan stops at the first element.
    """
    scanner = expat.ParserCreate()
    span: list[int] = []

    def doctype(name: str, _system: str | None, _public: str | None, internal_subset: int) -> None:
        if name != doctype_root or internal_subset:
            _reject_dtd()
        # Expat reports the index after the external ID. Strip from the declaration's start.
        start = data.rfind(b"<!DOCTYPE", 0, scanner.CurrentByteIndex)
        if start < 0:
            raise ValueError("Encode a CI report that declares a DTD as UTF-8.")
        span.append(start)

    def first(_name: str, _attributes: dict) -> None:
        span.append(scanner.CurrentByteIndex)
        raise _Prolog

    scanner.StartDoctypeDeclHandler = doctype
    scanner.StartElementHandler = first
    try:
        scanner.Parse(data, True)
    except _Prolog:
        pass
    except (expat.ExpatError, LookupError):
        return None  # The full parse reports the error with the report path.
    return (span[0], span[1]) if len(span) == 2 else None


def _parse(data: bytes, path: Path, doctype_root: str | None, start, end) -> None:
    """Stream a report through expat and call start(tag, attributes) and end(tag) for each element.

    The parser builds no tree, so memory stays bounded by the caller's records. The parse skips the
    one accepted DTD declaration, so that a reference to an undeclared entity is an error.
    """
    parser = expat.ParserCreate()
    depth = elements = 0

    def element_start(name: str, attributes: dict[str, str]) -> None:
        nonlocal depth, elements
        depth += 1
        elements += 1
        if depth > MAX_XML_DEPTH:
            raise ValueError(f"CI reports cannot nest XML elements deeper than {MAX_XML_DEPTH} levels.")
        if elements > MAX_XML_ELEMENTS:
            raise ValueError(f"CI reports cannot contain more than {MAX_XML_ELEMENTS} XML elements.")
        start(name, attributes)

    def element_end(name: str) -> None:
        nonlocal depth
        depth -= 1
        end(name)

    # Any declaration left after the accepted one is removed is rejected.
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_dtd
    parser.SkippedEntityHandler = _reject_dtd
    parser.StartElementHandler = element_start
    parser.EndElementHandler = element_end
    span = _doctype_span(data, doctype_root)
    view = memoryview(data)
    try:
        if span:
            parser.Parse(view[:span[0]], False)
            parser.Parse(view[span[1]:], True)
        else:
            parser.Parse(view, True)
    except LookupError as exc:
        raise ValueError(f"Unsupported XML encoding in {path}.") from exc
    except expat.ExpatError as exc:
        raise ValueError(f"Invalid XML in {path}.") from exc


def _uint(tag: str, attributes: dict[str, str], attribute: str) -> int:
    value = attributes.get(attribute, "")
    if not re.fullmatch(r"[0-9]{1,16}", value) or int(value) > INTEGER_LIMIT:
        raise ValueError(f"{tag} requires a nonnegative integer for {attribute}.")
    return int(value)


def _outcome(attributes: dict[str, str], outcomes: list[str]) -> str:
    status = attributes.get("status")
    if outcomes:
        # pytest 9 writes one result element per subtest, so one testcase can hold a skipped
        # subtest and a failed one. The most severe result decides, so a skip cannot hide a failure.
        outcome = min(outcomes, key=_SEVERITY.index)
    else:
        suppressed = status == "notrun" and attributes.get("result") == "suppressed"
        outcome = "disabled" if status == "disabled" or suppressed else "passed"
    if status is not None and status not in _OUTCOMES[outcome]:
        raise ValueError("Unsupported or conflicting JUnit testcase status.")
    result = attributes.get("result")
    if result not in {None, "completed", outcome} and not (outcome == "disabled" and result == "suppressed"):
        raise ValueError("Unsupported or conflicting JUnit testcase result.")
    return outcome


def _suite(attributes: dict[str, str], counts: dict[str, int]) -> dict[str, int]:
    """Check a suite's declared totals against its testcases and return the totals to report.

    pytest 9 counts each unittest subtest in tests, failures, errors, and skipped, but writes one
    testcase per test. A declared total can therefore exceed the testcases. Report the larger
    failure, error, and skip totals so that a failing subtest blocks. Passed tests come only from
    testcases, so a declared total cannot raise them.
    """
    def declared(key: str) -> int | None:
        return _uint("testsuite", attributes, key) if key in attributes else None

    # Producers differ on whether skipped includes disabled tests. A disabled count above the
    # disabled testcases would mean that a listed test counted as passed did not run.
    disabled = declared("disabled")
    if disabled is not None and disabled > counts["disabled"]:
        raise ValueError("JUnit suite disabled count exceeds its disabled testcases.")
    tests = declared("tests")
    if tests is not None and tests < counts["tests"]:
        raise ValueError("JUnit suite tests count disagrees with testcase results.")
    # Only tests that the suite declares beyond its testcases can carry extra subtest results.
    surplus = 0 if tests is None else tests - counts["tests"]
    for key in ("failures", "errors"):
        value = declared(key)
        if value is None:
            continue
        if not 0 <= value - counts[key] <= surplus:
            raise ValueError(f"JUnit suite {key} count disagrees with testcase results.")
        surplus -= value - counts[key]
        counts[key] = value
    skipped = declared("skipped")
    if skipped is not None:
        extra = skipped - counts["skipped"] - counts["disabled"]
        if 0 < extra <= surplus:
            counts["skipped"] += extra
        elif skipped not in {counts["skipped"], counts["skipped"] + counts["disabled"]}:
            raise ValueError("JUnit suite skipped count disagrees with testcase results.")
    return counts


def _junit(data: bytes, path: Path) -> dict[str, int]:
    """Count JUnit testcase outcomes while the report streams through the parser."""
    # Each frame is [kind, attributes, counts or outcomes]. Kind "other" covers ignored content.
    stack: list[list] = []
    total: dict[str, int] = {}

    def add(target: dict[str, int], counts: dict[str, int]) -> None:
        for key, value in counts.items():
            target[key] += value

    def start(tag: str, attributes: dict[str, str]) -> None:
        if not stack:
            if tag not in {"testsuite", "testsuites"}:
                raise ValueError("Unsupported JUnit suite structure.")
            stack.append(["suite", attributes, dict.fromkeys(_COUNTS, 0)])
            return
        kind = stack[-1][0]
        if kind == "suite" and tag == "testsuite":
            if sum(frame[0] == "suite" for frame in stack) > 32:
                raise ValueError("Unsupported JUnit suite structure.")
            stack.append(["suite", attributes, dict.fromkeys(_COUNTS, 0)])
        elif kind == "suite" and tag == "testcase":
            # Node's built-in reporter writes top-level tests directly under <testsuites>.
            if not attributes.get("name", "").strip():
                raise ValueError("Each JUnit testcase needs a name.")
            stack.append(["case", attributes, []])
        elif kind == "suite":
            if tag not in {"properties", "system-err", "system-out"}:
                raise ValueError("Unsupported JUnit suite element.")
            stack.append(["other"])
        elif kind == "case":
            if tag in {"error", "failure", "skipped"}:
                stack[-1][2].append(tag)
            elif tag not in {"properties", "system-out", "system-err"}:
                raise ValueError("Unsupported JUnit testcase result element.")
            stack.append(["other"])
        else:
            stack.append(["other"])

    def end(_tag: str) -> None:
        frame = stack.pop()
        if frame[0] == "case":
            outcome = _outcome(frame[1], frame[2])
            counts = stack[-1][2]
            counts["tests"] += 1
            counts["passed" if outcome == "passed" else _TOTALS[outcome]] += 1
        elif frame[0] == "suite":
            counts = _suite(frame[1], frame[2])
            if stack:
                add(stack[-1][2], counts)
            else:
                total.update(counts)

    _parse(data, path, None, start, end)
    if not total:
        raise ValueError("Unsupported JUnit suite structure.")
    return total


def _merge(values: array) -> array:
    """Sort encoded lines (number * 2 + hit) and merge repeats of one line: covered when any repeat is."""
    merged = array("Q")
    last = -1
    ordered = all(values[i] <= values[i + 1] for i in range(len(values) - 1))
    for value in (values if ordered else sorted(values)):
        if value >> 1 == last:
            merged[-1] |= value & 1
        else:
            merged.append(value)
            last = value >> 1
    return merged


def _coverage(data: bytes, path: Path) -> int:
    """Compute line coverage in basis points while the report streams through the parser.

    Memory budget: the report bytes, 8 bytes per line in arrays, and about 40 more bytes per line of
    one class or file while its lines are sorted. Reports list lines in order, which skips the sort.
    An ElementTree element costs several hundred bytes.
    """
    stack: list[str] = []
    root: dict[str, str] = {}
    files: dict[str, array] = {}
    filename = ""
    own = array("Q")
    methods = array("Q")

    def line(attributes: dict[str, str], method: bool) -> int:
        number = _uint("line", attributes, "number")
        if number < 1 and not method:
            raise ValueError("Cobertura line numbers start at one.")
        return number * 2 + (_uint("line", attributes, "hits") > 0)

    def start(tag: str, attributes: dict[str, str]) -> None:
        nonlocal filename, own, methods
        stack.append(tag)
        depth = len(stack)
        if depth == 1:
            if tag != "coverage":
                raise ValueError("Expected a Cobertura coverage report.")
            root.update(attributes)
        elif depth >= 5 and stack[:5] == _CLASS:
            if depth == 5:
                filename = attributes.get("filename", "")
                if not filename.strip():
                    raise ValueError("Cobertura class is missing its source filename.")
                own, methods = array("Q"), array("Q")
            elif depth == 7 and stack[5:] == ["lines", "line"]:
                own.append(line(attributes, False))
            elif depth == 9 and stack[5:] == ["methods", "method", "lines", "line"]:
                methods.append(line(attributes, True))

    def end(_tag: str) -> None:
        if stack == _CLASS:
            merged = _merge(own)
            # Method lines repeat class lines, and several methods can share a line. A method line
            # that the class omits or reports differently would be left out of the totals.
            at = 0
            for value in _merge(methods):
                while at < len(merged) and merged[at] >> 1 < value >> 1:
                    at += 1
                if at == len(merged) or merged[at] != value:
                    raise ValueError("Cobertura method lines disagree with their class lines.")
            # One source file can appear under several spellings, such as src/./a.py.
            files.setdefault(posixpath.normpath(filename), array("Q")).extend(merged)
        stack.pop()

    _parse(data, path, "coverage", start, end)
    covered = _uint("coverage", root, "lines-covered")
    valid = _uint("coverage", root, "lines-valid")
    if not 0 <= covered <= valid or not valid:
        raise ValueError("Invalid Cobertura covered or valid line count.")
    lines = hits = 0
    for name in list(files):
        merged = _merge(files.pop(name))
        lines += len(merged)
        hits += sum(value & 1 for value in merged)
    if lines != valid or hits != covered:
        raise ValueError("Cobertura totals disagree with the reported source lines.")
    return 10000 * covered // valid


def collect(junit: Path, coverage: Path) -> dict[str, int]:
    """Count JUnit testcase outcomes and compute Cobertura line coverage in basis points."""
    metrics, _ = _collect_artifacts(junit, coverage, None, None)
    return metrics


def _extra(data: bytes) -> dict[str, int]:
    values = strict_json(data.decode("utf-8"))
    for key, value in values.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key):
            raise ValueError("Invalid extra metric name.")
        if type(value) is not int or not 0 <= value <= INTEGER_LIMIT:
            raise ValueError(f"Invalid integer value for {key}.")
    return values


def file_sha256(path: Path) -> str:
    """Stream the bytes of a regular deployment artifact into a SHA-256 digest."""
    if not path.is_file():
        raise ValueError(f"Expected a regular deployment artifact at {path}.")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _collect_artifacts(junit: Path, coverage: Path, extra: Path | None,
                       artifact: Path | None) -> tuple[dict[str, int], dict[str, str]]:
    hashes = {}

    def read(name: str, path: Path, limit: int) -> bytes:
        data = _read(path, limit)
        hashes[name] = hashlib.sha256(data).hexdigest()
        return data

    counts = _junit(read("junit", junit, REPORT_LIMIT), junit)
    if not counts["tests"]:
        raise ValueError("JUnit contains no testcases.")
    values = {
        "tests_passed": counts["passed"],
        "tests_failed": counts["failures"] + counts["errors"],
        "tests_skipped": counts["skipped"] + counts["disabled"],
        "line_coverage_bp": _coverage(read("coverage", coverage, REPORT_LIMIT), coverage),
    }
    if extra is not None:
        extras = _extra(read("extra_metrics", extra, 32 * 1024))
        if values.keys() & extras.keys() or "test_exit_code" in extras:
            raise ValueError("Extra metrics cannot replace built-in metrics.")
        values.update(extras)
    if artifact is not None:
        hashes["artifact"] = file_sha256(artifact)
    return values, hashes


def verify_artifacts(args: argparse.Namespace) -> int:
    evidence = strict_json(_read(args.evidence, 64 * 1024).decode("utf-8"))
    values, hashes = _collect_artifacts(args.junit, args.coverage, args.extra_metrics, args.artifact)
    if evidence.get("artifacts") != hashes:
        raise ValueError("Artifact digests differ from the supplied evidence.")
    observed = evidence.get("metrics")
    if not isinstance(observed, dict) or any(type(value) is not int for value in observed.values()):
        raise ValueError("Evidence must contain integer metrics.")
    exit_code = observed.get("test_exit_code")
    if exit_code is None or not 0 <= exit_code <= 255:
        raise ValueError("Invalid test exit code in evidence.")
    if observed != {**values, "test_exit_code": exit_code}:
        raise ValueError("Artifact metrics differ from the supplied evidence.")
    print(json.dumps({"verified_artifacts": hashes, "recomputed_metrics": values}, sort_keys=True))
    return 0


def _identity(args: argparse.Namespace) -> dict:
    _repository(args.repository)
    _number(args.number)
    for sha in (args.head, args.base, args.tested):
        _sha(sha)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. /-]{0,99}", args.name):
        raise ValueError("Invalid check run name.")
    url = urlsplit(args.run_url)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or any(c.isspace() or ord(c) < 32 for c in args.run_url)):
        raise ValueError("Supply an HTTPS run URL from the trusted CI controller.")
    identity = [args.repository.lower(), args.number, args.base, args.head, args.tested, args.name, args.run_url]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return {"name": args.name, "head_sha": args.head, "external_id": attempt_id(args.number, digest)}


def _check(api: GitHub, method: str, path: str, payload: dict | None = None) -> dict:
    select = "{id,name,head_sha,external_id,status,conclusion}"
    if payload is None:
        return api._api(method, path, select=select)
    with TemporaryDirectory() as tmp:
        body = Path(tmp) / "check.json"
        body.write_text(json.dumps(payload), encoding="utf-8")
        return api._api(method, path, "--input", str(body), select=select)


def _confirm(response: dict, expected: dict) -> None:
    if type(response.get("id")) is not int or response["id"] <= 0:
        raise ValueError("GitHub returned an invalid check ID.")
    if any(key not in response or response[key] != value for key, value in expected.items()):
        raise ValueError("GitHub did not confirm the expected check run identity and state.")


def begin(args: argparse.Namespace) -> int:
    identity = _identity(args)
    api = GitHub(Path.cwd())
    # Branch protection reads statuses on the PR head, so mark both commits pending.
    for sha in dict.fromkeys((args.tested, args.head)):
        api.gate_status(args.repository, sha, "pending", "CI measurements in progress")
    payload = {**identity, "status": "in_progress"}
    result = _check(api, "POST", f"/repos/{args.repository}/check-runs", payload)
    _confirm(result, {**payload, "conclusion": None})
    print(json.dumps({"check_id": result["id"], **identity, "tested": args.tested}, sort_keys=True))
    return 0


def publish(args: argparse.Namespace) -> int:
    identity = _identity(args)
    if args.check_id <= 0:
        raise ValueError("Supply the check ID issued by begin.")
    if datetime.fromisoformat(args.measured_at).utcoffset() is None:
        raise ValueError("Measurement time must include a timezone.")
    if not 0 <= args.test_exit <= 255:
        raise ValueError("Test exit code must be in the range 0 to 255.")
    actual = run(args.checkout, "git", "--no-replace-objects", "rev-list", "-1", "--parents", "HEAD").split()
    if actual != [args.tested, args.base, args.head]:
        raise ValueError("HEAD must be the tested merge commit with the specified base and head parents.")
    metrics, hashes = _collect_artifacts(args.junit, args.coverage, args.extra_metrics, args.artifact)
    metrics["test_exit_code"] = args.test_exit
    evidence = {"version": 1, "repository": args.repository, "number": args.number,
                "base": args.base, "head": args.head, "tested": args.tested, "metrics": metrics,
                "measured_at": args.measured_at, "run_url": args.run_url, "artifacts": hashes}
    api = GitHub(Path.cwd())
    endpoint = f"/repos/{args.repository}/check-runs/{args.check_id}"
    expected = {**identity, "id": args.check_id}
    _confirm(_check(api, "GET", endpoint), {**expected, "status": "in_progress", "conclusion": None})
    update = {"status": "completed", "conclusion": "success",
              "output": {"title": "CI metrics collected", "summary": json.dumps(evidence, sort_keys=True)}}
    _confirm(_check(api, "PATCH", endpoint, update), {**expected, "status": "completed", "conclusion": "success"})
    print(json.dumps(evidence, sort_keys=True))
    return 0


def add_commands(subparsers) -> None:
    parser = subparsers.add_parser("publish", help="Publish reports from a trusted CI run")
    start = subparsers.add_parser("begin", help="Mark the tested merge pending and open a CI measurement check")
    for command in (parser, start):
        command.add_argument("--repository", required=True, help="GitHub OWNER/REPO")
        command.add_argument("--number", required=True, type=int, help="Pull request number")
        command.add_argument("--base", required=True, help="Base commit of the tested merge")
        command.add_argument("--head", required=True, help="Pull request head commit")
        command.add_argument("--tested", required=True, help="Tested merge commit SHA")
        command.add_argument("--name", default="check-this/metrics", help="GitHub check name")
        command.add_argument("--run-url", required=True, help="Unique HTTPS run URL for this CI attempt")
    start.set_defaults(handler=begin)
    parser.add_argument("--check-id", required=True, type=int, help="ID returned by begin")
    parser.add_argument("--checkout", type=Path, default=Path.cwd(), help="Checkout of the tested merge")
    parser.add_argument("--measured-at", required=True, help="Timezone-aware ISO 8601 time of the test run")
    parser.add_argument("--test-exit", required=True, type=int, help="Actual test process exit status")
    parser.set_defaults(handler=publish)
    verify = subparsers.add_parser("verify-artifacts", help="Verify hashes and metrics against the original reports")
    verify.add_argument("--evidence", required=True, type=Path, help="Original check summary JSON file")
    verify.set_defaults(handler=verify_artifacts)
    for command in (parser, verify):
        command.add_argument("--junit", required=True, type=Path, help="JUnit XML report")
        command.add_argument("--coverage", required=True, type=Path, help="Cobertura XML report")
        command.add_argument("--extra-metrics", type=Path, help="Trusted JSON file of additional integer metrics")
        command.add_argument("--artifact", required=True, type=Path, help="Deployable artifact to bind to the evidence")
