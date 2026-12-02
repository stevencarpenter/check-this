"""Collect numeric evidence from trusted CI and publish it to a pull request head."""

import argparse
import hashlib
import json
import posixpath
import re
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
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


def _without_doctype(data: bytes, doctype_root: str | None) -> bytes:
    """Return the report without its DTD declaration, after bounding its depth and element count.

    Accept only an external declaration for doctype_root, which expat never fetches. ElementTree then
    parses the report as if it had no DTD and rejects every undeclared entity reference.
    The scan covers the whole document so that the limits apply before ElementTree builds a tree.
    """
    scanner = expat.ParserCreate()
    span = []
    depth = elements = 0

    def doctype(name: str, _system: str | None, _public: str | None, internal_subset: int) -> None:
        if name != doctype_root or internal_subset:
            raise ValueError("CI reports must omit XML DTDs and internal DTD subsets.")
        # Expat reports the index after the external ID. Strip from the declaration's start.
        start = data.rfind(b"<!DOCTYPE", 0, scanner.CurrentByteIndex)
        if start < 0:
            raise ValueError("Encode a CI report that declares a DTD as UTF-8.")
        span.append(start)

    def start(_name: str, _attributes: dict) -> None:
        nonlocal depth, elements
        if not elements:
            span.append(scanner.CurrentByteIndex)
        depth += 1
        elements += 1
        if depth > MAX_XML_DEPTH:
            raise ValueError(f"CI reports cannot nest XML elements deeper than {MAX_XML_DEPTH} levels.")
        if elements > MAX_XML_ELEMENTS:
            raise ValueError(f"CI reports cannot contain more than {MAX_XML_ELEMENTS} XML elements.")

    def end(_name: str) -> None:
        nonlocal depth
        depth -= 1

    scanner.StartDoctypeDeclHandler = doctype
    scanner.StartElementHandler = start
    scanner.EndElementHandler = end
    try:
        scanner.Parse(data, True)
    except expat.ExpatError:
        return data  # ElementTree reports the parse error with the report path.
    if len(span) == 2:
        return data[:span[0]] + data[span[1]:]
    return data


class _NoDoctype(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        # _without_doctype removed the one accepted declaration. Any other declaration is rejected.
        raise ValueError("CI reports must omit XML DTDs and internal DTD subsets.")


def _read(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError(f"Expected a regular file for {path}.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} exceeds the {limit}-byte limit.")
    return data


def _report(data: bytes, path: Path, doctype_root: str | None = None) -> ET.Element:
    try:
        return ET.fromstring(_without_doctype(data, doctype_root), parser=ET.XMLParser(target=_NoDoctype()))
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML in {path}.") from exc
    except LookupError as exc:
        raise ValueError(f"Unsupported XML encoding in {path}.") from exc


def _uint(node: ET.Element, attribute: str) -> int:
    value = node.get(attribute, "")
    if not re.fullmatch(r"[0-9]{1,16}", value) or int(value) > INTEGER_LIMIT:
        raise ValueError(f"{node.tag} requires a nonnegative integer for {attribute}.")
    return int(value)


def _junit(node: ET.Element, depth: int = 0) -> dict[str, int]:
    if node.tag not in {"testsuite", "testsuites"} or depth > 32:
        raise ValueError("Unsupported JUnit suite structure.")
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "disabled": 0}
    for child in node:
        if child.tag == "testsuite":
            for key, value in _junit(child, depth + 1).items():
                counts[key] += value
        elif child.tag == "testcase":
            # Node's built-in reporter writes top-level tests directly under <testsuites>.
            if not child.get("name", "").strip():
                raise ValueError("Each JUnit testcase needs a name.")
            outcomes = []
            for detail in child:
                if detail.tag in {"error", "failure", "skipped"}:
                    outcomes.append(detail.tag)
                elif detail.tag not in {"properties", "system-out", "system-err"}:
                    raise ValueError("Unsupported JUnit testcase result element.")
            if len(set(outcomes)) > 1:
                raise ValueError("Conflicting JUnit testcase results.")
            status = child.get("status")
            if outcomes:
                outcome = outcomes[0]
            else:
                suppressed = status == "notrun" and child.get("result") == "suppressed"
                outcome = "disabled" if status == "disabled" or suppressed else "passed"
            if status is not None and status not in _OUTCOMES[outcome]:
                raise ValueError("Unsupported or conflicting JUnit testcase status.")
            result = child.get("result")
            if result not in {None, "completed", outcome} and not (outcome == "disabled" and result == "suppressed"):
                raise ValueError("Unsupported or conflicting JUnit testcase result.")
            counts["tests"] += 1
            if outcome != "passed":
                counts[_TOTALS[outcome]] += 1
        elif child.tag not in {"properties", "system-err", "system-out"}:
            raise ValueError("Unsupported JUnit suite element.")
    # Producers differ on whether skipped includes disabled tests. A disabled count above the
    # disabled testcases would mean that a listed test counted as passed did not run.
    if "disabled" in node.attrib and _uint(node, "disabled") > counts["disabled"]:
        raise ValueError("JUnit suite disabled count exceeds its disabled testcases.")
    for key in ("tests", "failures", "errors"):
        if key in node.attrib and _uint(node, key) != counts[key]:
            raise ValueError(f"JUnit suite {key} count disagrees with testcase results.")
    if "skipped" in node.attrib and _uint(node, "skipped") not in {counts["skipped"], counts["skipped"] + counts["disabled"]}:
        raise ValueError("JUnit suite skipped count disagrees with testcase results.")
    return counts


def _coverage(root: ET.Element) -> int:
    if root.tag != "coverage":
        raise ValueError("Expected a Cobertura coverage report.")
    covered = _uint(root, "lines-covered")
    valid = _uint(root, "lines-valid")
    if not 0 <= covered <= valid or not valid:
        raise ValueError("Invalid Cobertura covered or valid line count.")
    lines: dict[tuple[str, int], bool] = {}
    for cls in root.findall("./packages/package/classes/class"):
        filename = cls.get("filename", "")
        if not filename.strip():
            raise ValueError("Cobertura class is missing its source filename.")
        own: dict[int, bool] = {}
        for line in cls.findall("./lines/line"):
            number = _uint(line, "number")
            if number < 1:
                raise ValueError("Cobertura line numbers start at one.")
            hit = _uint(line, "hits") > 0
            own[number] = own.get(number, False) or hit
        # Method lines repeat class lines, and several methods can share a line. A method line
        # that the class omits or reports differently would be left out of the totals.
        methods: dict[int, bool] = {}
        for line in cls.findall("./methods/method/lines/line"):
            number, hit = _uint(line, "number"), _uint(line, "hits") > 0
            methods[number] = methods.get(number, False) or hit
        if any(own.get(number) != hit for number, hit in methods.items()):
            raise ValueError("Cobertura method lines disagree with their class lines.")
        # One source file can appear under several spellings, such as src/./a.py.
        path = posixpath.normpath(filename)
        for number, hit in own.items():
            key = path, number
            lines[key] = lines.get(key, False) or hit
    if len(lines) != valid or sum(lines.values()) != covered:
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

    counts = _junit(_report(read("junit", junit, REPORT_LIMIT), junit))
    if not counts["tests"]:
        raise ValueError("JUnit contains no testcases.")
    failed = counts["failures"] + counts["errors"]
    skipped = counts["skipped"] + counts["disabled"]
    values = {
        "tests_passed": counts["tests"] - failed - skipped,
        "tests_failed": failed, "tests_skipped": skipped,
        "line_coverage_bp": _coverage(_report(read("coverage", coverage, REPORT_LIMIT), coverage, "coverage")),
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
