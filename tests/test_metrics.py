import argparse
import contextlib
import hashlib
import io
import json
import random
import subprocess
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

from check_this import metrics


class MetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.junit = self.root / "junit.xml"
        self.cover = self.root / "coverage.xml"
        self.junit.write_text("""<testsuites tests="5"><testsuite tests="5" failures="1" errors="1" skipped="1">
          <testcase name="one"/><testcase name="two"/><testcase name="bad"><failure/></testcase>
          <testcase name="exception"><error/></testcase><testcase name="skip"><skipped/></testcase>
          </testsuite></testsuites>""")
        self.cover.write_text("""<coverage lines-valid="3" lines-covered="2"><packages><package>
          <classes><class filename="quota.py"><lines><line number="1" hits="7"/>
          <line number="3" hits="1"/><line number="4" hits="0"/></lines></class></classes>
          </package></packages></coverage>""")

    def test_counts_actual_cases_and_unique_lines(self):
        self.assertEqual(metrics.collect(self.junit, self.cover), {
            "tests_passed": 2, "tests_failed": 2, "tests_skipped": 1, "line_coverage_bp": 6666,
        })

    def test_producer_formats(self):
        # Reduced from CTest 4.5 --output-junit: pass, fail, SKIP_RETURN_CODE skip, and DISABLED.
        ctest = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="(empty)" tests="4" failures="1" disabled="1" skipped="1" hostname="" time="0">
  <testcase name="pass" classname="pass" status="run"><properties/><system-out></system-out></testcase>
  <testcase name="fail" classname="fail" status="fail"><failure message="Failed"/><properties/></testcase>
  <testcase name="skip" classname="skip" status="notrun"><skipped message="SKIP_RETURN_CODE=77"/></testcase>
  <testcase name="dis" classname="dis" time="0" status="disabled"><system-out>Disabled</system-out></testcase>
</testsuite>"""
        # Reduced from node --test --test-reporter=junit: top-level tests sit directly under <testsuites>.
        node = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testcase name="top" time="0.000381" classname="test"/>
  <testcase name="skipme" classname="test"><skipped type="skipped" message="true"/></testcase>
  <testcase name="bad" classname="test" failure="x"><failure type="testCodeFailure" message="x">x</failure></testcase>
  <testsuite name="suite" disabled="0" errors="0" tests="1" failures="0" skipped="0">
    <testcase name="inner" classname="suite"/>
  </testsuite>
  <!-- tests 4 -->
</testsuites>"""
        # Reduced from gcovr 8.8 --cobertura, which declares an external DTD.
        gcovr = """<?xml version='1.0' encoding='utf-8'?>
<!DOCTYPE coverage SYSTEM 'https://github.com/cobertura/cobertura/blob/e5eea8679ebce047ec6ccdfdbf6cf2c14b376875/cobertura/src/site/htdocs/xml/coverage-04.dtd'>
<coverage line-rate="1.0" lines-covered="1" lines-valid="1" version="gcovr 8.8"><packages><package name="">
<classes><class name="m_c" filename="m.c"><methods><method name="main"><lines><line number="1" hits="1"/></lines>
</method></methods><lines><line number="1" hits="1" branch="false"/></lines></class></classes></package></packages></coverage>"""
        self.cover.write_text(gcovr)
        for report, expected in ((ctest, {"tests_passed": 1, "tests_failed": 1, "tests_skipped": 2}),
                                 (node, {"tests_passed": 2, "tests_failed": 1, "tests_skipped": 1})):
            with self.subTest(report=report[:60]):
                self.junit.write_text(report)
                self.assertEqual(metrics.collect(self.junit, self.cover), {**expected, "line_coverage_bp": 10000})

    def test_junit_inconsistencies(self):
        for invalid in (
            '<testsuite tests="0"><testcase name="only"/></testsuite>',
            # Extra failures need tests that the suite declares beyond its testcases.
            '<testsuite tests="1" failures="1"><testcase name="only"/></testsuite>',
            # Failures and errors together cannot use more than the declared surplus.
            '<testsuite tests="2" failures="1" errors="1"><testcase name="only"/></testsuite>',
            # Without a declared tests total there is no surplus for extra failures.
            '<testsuite failures="1"><testcase name="only"/></testsuite>',
            '<testsuite failures="0"><testcase name="bad"><failure/></testcase></testsuite>',
            '<testsuite errors="0"><testcase name="broken"><error/></testcase></testsuite>',
            '<testsuite><testcase name="retry"><flakyFailure/></testcase></testsuite>',
            '<testsuite><testcase name="x" status="notrun"/></testsuite>',
            '<testsuite><testcase name="x" status="disabled"><failure/></testcase></testsuite>',
            '<testsuite skipped="3" disabled="1"><testcase name="a"/><testcase name="x" status="disabled"/></testsuite>',
            '<testsuite><testcase name="x" status="notrun" result="suppressed"><failure/></testcase></testsuite>',
            '<testsuite><testcase name="x" result="suppressed"/></testsuite>',
            '<testsuites/>', "<invalid", '<!DOCTYPE testsuite><testsuite/>',
            '<!DOCTYPE testsuite SYSTEM "junit.dtd"><testsuite><testcase name="x"/></testsuite>',
        ):
            with self.subTest(invalid=invalid):
                self.junit.write_text(invalid)
                with self.assertRaises(ValueError):
                    metrics.collect(self.junit, self.cover)

    def test_googletest_suppressed_test_is_disabled(self):
        self.junit.write_text('<testsuite tests="2" failures="0" disabled="1" skipped="0" errors="0">'
                              '<testcase name="a" status="run" result="completed"/>'
                              '<testcase name="b" status="notrun" result="suppressed"/></testsuite>')
        self.assertEqual(metrics.collect(self.junit, self.cover), {
            "tests_passed": 1, "tests_failed": 0, "tests_skipped": 1, "line_coverage_bp": 6666,
        })

    def test_skipped_attribute_may_include_disabled_tests(self):
        for attribute, accepted in (("1", True), ("0", True), ("2", True), ("3", False)):
            with self.subTest(skipped=attribute):
                self.junit.write_text(f'<testsuite tests="3" skipped="{attribute}" disabled="1">'
                                      '<testcase name="a"/><testcase name="b" status="disabled"/>'
                                      '<testcase name="c"><skipped/></testcase></testsuite>'
                                      if attribute in {"2", "3"} else
                                      f'<testsuite tests="2" skipped="{attribute}" disabled="1">'
                                      '<testcase name="a"/><testcase name="b" status="disabled"/></testsuite>')
                if accepted:
                    self.assertEqual(metrics.collect(self.junit, self.cover)["tests_skipped"],
                                     2 if attribute in {"2", "3"} else 1)
                else:
                    with self.assertRaisesRegex(ValueError, "skipped count"):
                        metrics.collect(self.junit, self.cover)

    def test_disabled_attribute_is_bounded_by_disabled_testcases(self):
        self.junit.write_text('<testsuite tests="2" disabled="1"><testcase name="a"/><testcase name="b" status="disabled"/></testsuite>')
        self.assertEqual(metrics.collect(self.junit, self.cover)["tests_passed"], 1)
        self.junit.write_text('<testsuite tests="1" disabled="1"><testcase name="a"/></testsuite>')
        with self.assertRaisesRegex(ValueError, "disabled count"):
            metrics.collect(self.junit, self.cover)

    def test_cobertura_method_lines_match_class_lines(self):
        def report(method_line, files=("m.c",), valid=1):
            classes = "".join(f'<class filename="{f}"><methods><method name="main"><lines>{method_line}</lines></method>'
                              f'</methods><lines><line number="1" hits="1"/></lines></class>' for f in files)
            return (f'<coverage lines-covered="{valid}" lines-valid="{valid}"><packages><package><classes>{classes}'
                    '</classes></package></packages></coverage>')
        for method_line in ('<line number="2" hits="0"/>', '<line number="1" hits="0"/>',
                            '<line number="1" hits="0"/><line number="1" hits="0"/>'):
            with self.subTest(method_line=method_line):
                self.cover.write_text(report(method_line))
                with self.assertRaisesRegex(ValueError, "method lines"):
                    metrics.collect(self.junit, self.cover)
        self.cover.write_text(report('<line number="1" hits="3"/>', files=("a.py", " a.py"), valid=2))
        self.assertEqual(metrics.collect(self.junit, self.cover)["line_coverage_bp"], 10000)
        # Two methods on one line: the line is covered when either method ran.
        self.cover.write_text(report('<line number="1" hits="2"/><line number="1" hits="0"/>'))
        self.assertEqual(metrics.collect(self.junit, self.cover)["line_coverage_bp"], 10000)
        # One file under two spellings counts once, so the declared totals disagree.
        self.cover.write_text(report('<line number="1" hits="1"/>', files=("src/a.py", "src/./a.py"), valid=2))
        with self.assertRaisesRegex(ValueError, "totals disagree"):
            metrics.collect(self.junit, self.cover)
        # Each duplicate class line is validated, including after a covered entry.
        self.cover.write_text(report('').replace('<line number="1" hits="1"/></lines></class>',
                                                 '<line number="1" hits="1"/><line number="1" hits="-1"/></lines></class>'))
        with self.assertRaisesRegex(ValueError, "hits"):
            metrics.collect(self.junit, self.cover)

    def test_unknown_encoding_is_invalid_input(self):
        self.junit.write_bytes(b'<?xml version="1.0" encoding="no-such-codec"?><testsuite/>')
        with self.assertRaisesRegex(ValueError, "encoding"):
            metrics.collect(self.junit, self.cover)

    def test_deeply_nested_report_is_rejected(self):
        depth = metrics.MAX_XML_DEPTH + 1
        self.junit.write_text("<testsuite><system-out>" + "<a>" * depth + "</a>" * depth + "</system-out></testsuite>")
        with self.assertRaisesRegex(ValueError, "deeper than 64"):
            metrics.collect(self.junit, self.cover)

    def test_element_count_limit_is_enforced(self):
        self.junit.write_text('<testsuite tests="3"><testcase name="a"/><testcase name="b"/><testcase name="c"/></testsuite>')
        with patch.object(metrics, "MAX_XML_ELEMENTS", 3):
            with self.assertRaisesRegex(ValueError, "more than 3 XML elements"):
                metrics.collect(self.junit, self.cover)
        with patch.object(metrics, "MAX_XML_ELEMENTS", 4):
            self.assertEqual(metrics._junit(self.junit.read_bytes(), self.junit)["tests"], 3)

    def test_nested_report_is_rejected_before_a_tree_is_built(self):
        data = b"<testsuite><system-out>" + b"<a>" * 7_000_000
        self.assertGreater(len(data), 20_000_000)
        self.junit.write_bytes(data)
        tracemalloc.start()
        try:
            with self.assertRaisesRegex(ValueError, "deeper than 64"):
                metrics.collect(self.junit, self.cover)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        # Reading the file costs about its size. The streaming parser builds no tree.
        self.assertLess(peak, len(data) * 3)

    def test_cobertura_inconsistencies(self):
        original = self.cover.read_text()
        for invalid in (
            original.replace('lines-valid="3"', 'lines-valid="0"'),
            original.replace('lines-covered="2"', 'lines-covered="3"'),
            original.replace('hits="0"', 'hits="-1"'),
            '<coverage lines-valid="1" lines-covered="1"/>',
            "<coverage/>", "<coverage",
            '<!DOCTYPE coverage SYSTEM "c.dtd" [<!ENTITY n "2">]>' + original,
            '<!DOCTYPE coverage SYSTEM "c.dtd">' + original.replace('lines-covered="2"', 'lines-covered="2&n;"'),
            '<!DOCTYPE coverage SYSTEM "c.dtd">' + original.replace("</coverage>", "&n;</coverage>"),
            '<!DOCTYPE report SYSTEM "c.dtd">' + original,
        ):
            with self.subTest(invalid=invalid):
                self.cover.write_text(invalid)
                with self.assertRaises(ValueError):
                    metrics.collect(self.junit, self.cover)

    def test_pytest_9_subtest_reports(self):
        # Reduced from pytest 9.2.0 --junitxml with unittest subTest. Suite totals count each subtest,
        # and each test has one testcase. A failing subtest adds a failure element to its testcase.
        passing = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest"
errors="0" failures="0" skipped="0" tests="5" time="0.013"><testcase classname="test_pass.T" name="test_pass"
time="0.003" /><testcase classname="test_pass.T" name="test_plain" time="0.000" /></testsuite></testsuites>"""
        mixed = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest"
errors="0" failures="1" skipped="1" tests="11" time="0.025"><testcase classname="test_sub.T" name="test_fail"
time="0.013"><failure message="AssertionError: 1 == 1">test_sub.py:12: AssertionError</failure></testcase>
<testcase classname="test_sub.T" name="test_pass" time="0.001" /><testcase classname="test_sub.T" name="test_plain"
time="0.000" /><testcase classname="test_sub.T" name="test_skip_sub" time="0.001"><skipped type="pytest.skip"
message="nope">test_sub.py:17: nope</skipped></testcase></testsuite></testsuites>"""
        two = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest"
errors="0" failures="2" skipped="0" tests="9" time="0.146"><testcase classname="test_two.T" name="test_two_fail"
time="0.121"><failure message="AssertionError: 1 != 0">test_two.py:7: AssertionError</failure><failure
message="AssertionError: 2 != 0">test_two.py:7: AssertionError</failure></testcase><testcase
classname="test_pass.T" name="test_pass" time="0.001" /><testcase classname="test_pass.T" name="test_plain"
time="0.000" /></testsuite></testsuites>"""
        # One test skips two subtests. Another skips one subtest and fails another, so its testcase
        # holds both a skipped and a failure element.
        skips = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest"
errors="0" failures="1" skipped="3" tests="7" time="0.022"><testcase classname="test_skipsub.T" name="test_skip_and_fail"
time="0.012"><skipped type="pytest.skip" message="skipped subtest">test_skipsub.py:10: skipped subtest</skipped><failure
message="AssertionError: 1 != 0">test_skipsub.py:15: AssertionError</failure></testcase><testcase
classname="test_skipsub.T" name="test_two_skipped" time="0.001"><skipped type="pytest.skip" message="skipped subtest">
test_skipsub.py:4: skipped subtest</skipped><skipped type="pytest.skip" message="skipped subtest">test_skipsub.py:4:
skipped subtest</skipped></testcase></testsuite></testsuites>"""
        for report, expected in ((passing, (2, 0, 0)), (mixed, (2, 1, 1)), (two, (2, 2, 0)), (skips, (0, 1, 3))):
            with self.subTest(report=report[-120:]):
                self.junit.write_text(report)
                found = metrics.collect(self.junit, self.cover)
                # Passed tests never exceed the testcases, and a failing subtest still counts as failed.
                self.assertEqual((found["tests_passed"], found["tests_failed"], found["tests_skipped"]), expected)

    def test_one_extra_skip_beside_a_disabled_test(self):
        # skipped="3" counts the skipped testcase, the disabled testcase, and one skipped subtest.
        self.junit.write_text('<testsuite tests="5" skipped="3" disabled="1"><testcase name="a"/>'
                              '<testcase name="b" status="disabled"/><testcase name="c"><skipped/></testcase></testsuite>')
        found = metrics.collect(self.junit, self.cover)
        self.assertEqual((found["tests_passed"], found["tests_failed"], found["tests_skipped"]), (1, 0, 3))

    def test_most_severe_testcase_result_decides(self):
        for elements, expected in (("<skipped/><failure/>", (0, 1, 0)), ("<failure/><skipped/>", (0, 1, 0)),
                                   ("<error/><skipped/>", (0, 1, 0)), ("<skipped/><skipped/>", (0, 0, 1))):
            with self.subTest(elements=elements):
                self.junit.write_text(f'<testsuite><testcase name="x">{elements}</testcase></testsuite>')
                found = metrics.collect(self.junit, self.cover)
                self.assertEqual((found["tests_passed"], found["tests_failed"], found["tests_skipped"]), expected)

    def test_coverage_memory_at_the_report_limit(self):
        # Shuffled line numbers force the sort, which is the costliest case.
        numbers = list(range(1, 1_200_001))
        random.Random(7).shuffle(numbers)
        head = f'<coverage lines-valid="{len(numbers)}" lines-covered="{len(numbers)}"><packages><package><classes>'
        body = "".join(f'<line number="{n}" hits="1"/>' for n in numbers)
        data = (head + '<class filename="a.py"><lines>' + body + "</lines></class></classes></package></packages></coverage>")
        del numbers, body
        self.cover.write_bytes(data.encode()[:metrics.REPORT_LIMIT])
        del data
        size = self.cover.stat().st_size
        self.assertGreater(size, metrics.REPORT_LIMIT - 64)
        # A report cut at the limit is invalid XML, so measure the largest valid prefix of whole lines.
        text = self.cover.read_bytes()
        text = text[:text.rindex(b"/>") + 2] + b"</lines></class></classes></package></packages></coverage>"
        count = text.count(b"<line ")
        text = text.replace(f'lines-valid="1200000" lines-covered="1200000"'.encode(),
                            f'lines-valid="{count}" lines-covered="{count}"'.encode(), 1)
        self.cover.write_bytes(text)
        del text
        tracemalloc.start()
        try:
            self.assertEqual(metrics._coverage(self.cover.read_bytes(), self.cover), 10000)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        # About 100 MiB at this limit. ElementTree needed several hundred bytes per element, over 350 MiB.
        self.assertLess(peak, 4 * metrics.REPORT_LIMIT)

    def test_extra_metrics_reject_ambiguous_values(self):
        extra = self.root / "extra.json"
        for value in ('[]', '{"hits":true}', '{"hits":2.0}', '{"hits":1,"hits":2}',
                      '{"hits":-1}', '{"hits":9007199254740992}', '{"bad name":0}'):
            with self.subTest(value=value):
                extra.write_text(value)
                with self.assertRaises(ValueError):
                    metrics._extra(extra.read_bytes())

    def test_publish_binds_evidence_to_real_merge(self):
        workspace = self.root / "checkout"
        workspace.mkdir()

        def git(*args):
            return subprocess.run(["git", "-c", "user.email=fixture@example.invalid",
                                   "-c", "user.name=Fixture", "-c", "commit.gpgsign=false",
                                   *args], cwd=workspace, check=True, text=True, capture_output=True).stdout.strip()

        git("init", "-b", "main")
        git("commit", "--allow-empty", "-m", "base")
        base = git("rev-parse", "HEAD")
        git("switch", "-c", "candidate")
        git("commit", "--allow-empty", "-m", "change")
        head = git("rev-parse", "HEAD")
        git("switch", "main")
        git("merge", "--no-ff", "candidate", "-m", "synthetic merge")
        tested = git("rev-parse", "HEAD")
        extra = self.root / "extra.json"
        extra.write_text('{"regressions":0}')
        artifact = self.root / "deployable.bin"
        original_artifact = bytes(range(256)) * 10000
        artifact.write_bytes(original_artifact)
        cli = argparse.ArgumentParser()
        metrics.add_commands(cli.add_subparsers())
        args = cli.parse_args(["publish", "--repository", "org/repo", "--number", "9", "--base", base,
                               "--head", head, "--tested", tested, "--checkout", str(workspace),
                               "--junit", str(self.junit), "--coverage", str(self.cover),
                               "--extra-metrics", str(extra), "--artifact", str(artifact), "--test-exit", "1", "--check-id", "32",
                               "--measured-at", "2026-11-30T04:50:01Z", "--run-url", "https://ci.example.org/run/99"])
        writes = []
        check = {}
        output = io.StringIO()

        def gh_stub(method, endpoint, *options, select):
            if options:
                self.assertEqual(options[0], "--input")
                payload = json.loads(Path(options[1]).read_text())
            if method == "POST":
                self.assertEqual(endpoint, "/repos/org/repo/check-runs")
                check.update(id=32, conclusion=None, **payload)
            else:
                self.assertEqual(endpoint, "/repos/org/repo/check-runs/32")
                if method == "PATCH":
                    self.assertEqual(check["status"], "in_progress")
                    check.update(payload)
                    writes.append(check.copy())
                else:
                    self.assertEqual(method, "GET")
            return check.copy()

        started = cli.parse_args(["begin", "--repository", args.repository, "--number", "9", "--base", base,
                                  "--head", head, "--tested", tested, "--run-url", args.run_url])
        with (patch.object(metrics.GitHub, "_api", side_effect=gh_stub),
              patch.object(metrics.GitHub, "gate_status") as status,
              contextlib.redirect_stdout(output)):
            self.assertEqual(started.handler(started), 0)
            self.assertEqual([c.args for c in status.call_args_list],
                             [(args.repository, sha, "pending", "CI measurements in progress") for sha in (tested, head)])
            self.assertEqual(json.loads(output.getvalue())["check_id"], 32)
            self.assertEqual(check["status"], "in_progress")
            original_id = check["external_id"]
            check["external_id"] = "different-run"
            with self.assertRaisesRegex(ValueError, "identity"):
                args.handler(args)
            self.assertFalse(writes)
            check["external_id"] = original_id
            self.assertEqual(args.handler(args), 0)
            with self.assertRaisesRegex(ValueError, "identity"):
                args.handler(args)
            evidence = json.loads(writes[0]["output"]["summary"])
            self.assertEqual(evidence, {"version": 1, "repository": "org/repo", "number": 9, "base": base,
                                        "head": head, "tested": tested, "run_url": args.run_url,
                                        "measured_at": args.measured_at, "artifacts": {
                                            name: hashlib.sha256(path.read_bytes()).hexdigest()
                                            for name, path in (("junit", self.junit), ("coverage", self.cover),
                                                               ("extra_metrics", extra), ("artifact", artifact))
                                        }, "metrics": {
                                            **metrics.collect(self.junit, self.cover), "regressions": 0, "test_exit_code": 1}})
            self.assertEqual(writes[0]["head_sha"], head)
            self.assertTrue(writes[0]["external_id"].startswith("pr/9/"))
            self.assertEqual(writes[0]["name"], "check-this/metrics")
            self.assertEqual(writes[0]["conclusion"], "success")
            archive = self.root / "evidence.json"
            archive.write_text(writes[0]["output"]["summary"])
            verify = cli.parse_args(["verify-artifacts", "--evidence", str(archive), "--junit", str(self.junit),
                                     "--coverage", str(self.cover), "--extra-metrics", str(extra),
                                     "--artifact", str(artifact)])
            self.assertEqual(verify.handler(verify), 0)
            artifact.write_bytes(original_artifact + b"changed")
            with self.assertRaisesRegex(ValueError, "digests"):
                verify.handler(verify)
            artifact.write_bytes(original_artifact)
            extra.write_text('{"regressions":0}\n')
            with self.assertRaisesRegex(ValueError, "digests"):
                verify.handler(verify)
            extra.write_text('{"regressions":0}')
            evidence["metrics"]["regressions"] = 1
            archive.write_text(json.dumps(evidence))
            with self.assertRaisesRegex(ValueError, "metrics differ"):
                verify.handler(verify)
            extra.write_text('{"tests_failed":0}')
            with self.assertRaisesRegex(ValueError, "replace"):
                args.handler(args)
            args.base, args.head = args.head, args.base
            with self.assertRaisesRegex(ValueError, "parents"):
                args.handler(args)
        self.assertEqual(len(writes), 1)
