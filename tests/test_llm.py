import asyncio
import json
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from check_this import server
from check_this.llm import Reviewer, ReviewJob, parse, run_review
from check_this.mutation import Jobs
import test_mutation

ANSWER = {"summary": "Adds is_adult.", "not_checked": "", "findings": [
    {"file": "calc.py", "line": 1, "severity": "minor", "category": "tests", "title": "Old line",
     "explanation": "e", "suggestion": "s", "confidence": "low"},
    {"file": "calc.py", "line": 6, "severity": "major", "category": "correctness", "title": "Boundary",
     "explanation": "e", "suggestion": "s", "confidence": "high"},
]}

FAKE_CODEX = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  case "$1" in --output-last-message) out="$2"; shift;; esac
  shift
done
cat > "$CHECK_THIS_FAKE_PROMPT"
printf '%s' "$CHECK_THIS_FAKE_ANSWER" > "$out"
"""


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.case = test_mutation.MutationTests("test_changed_lines_skip_tests_and_include_untracked_files")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.change("        self.assertTrue(is_adult(30))\n")
        self.repo, self.base = self.case.repo, self.case.base

    def review(self, reviewer):
        job = ReviewJob("t", self.repo, self.base, reviewer.backend)
        run_review(job, reviewer, None, "the age boundary")
        return job.report()

    def fake_codex(self, answer):
        bin_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in bin_dir.iterdir()] and bin_dir.rmdir())
        codex = bin_dir / "codex"
        codex.write_text(FAKE_CODEX)
        codex.chmod(codex.stat().st_mode | stat.S_IEXEC)
        prompt = bin_dir / "prompt"
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CHECK_THIS_FAKE_PROMPT": str(prompt),
               "CHECK_THIS_FAKE_ANSWER": answer}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        return prompt

    def test_codex_findings_are_ranked_and_marked(self):
        prompt = self.fake_codex(json.dumps(ANSWER))
        report = self.review(Reviewer("codex"))
        self.assertEqual(report["status"], "done", report)
        self.assertEqual([(f["line"], f["on_changed_line"]) for f in report["findings"]], [(6, True), (1, False)])
        text = prompt.read_text()
        self.assertIn(f"git diff --no-textconv {self.base}", text)
        self.assertIn("the age boundary", text)

    def test_codex_answer_without_json_is_an_error(self):
        self.fake_codex("I could not finish.")
        report = self.review(Reviewer("codex"))
        self.assertEqual(report["status"], "error")
        self.assertIn("no JSON object", report["error"])

    def test_openai_endpoint_receives_the_diff_and_falls_back_without_schema(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((body, self.headers.get("Authorization")))
                if "response_format" in body:
                    self.send_response(400)
                    self.end_headers()
                    return
                reply = {"choices": [{"message": {"content": "```json\n" + json.dumps(ANSWER) + "\n```"}}]}
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        os.environ["CHECK_THIS_TEST_KEY"] = "k"
        self.addCleanup(os.environ.pop, "CHECK_THIS_TEST_KEY")
        url = f"http://127.0.0.1:{httpd.server_port}/v1"
        report = self.review(Reviewer("openai", "m", None, url, "CHECK_THIS_TEST_KEY"))
        self.assertEqual(report["status"], "done", report)
        self.assertEqual(len(seen), 2)
        self.assertIn("return age >= 18", seen[1][0]["messages"][1]["content"])
        self.assertEqual(seen[1][1], "Bearer k")
        self.assertEqual(report["findings"][0]["title"], "Boundary")
        self.assertTrue(report["notes"])
        self.assertIn("The JSON schema", seen[1][0]["messages"][0]["content"])

    def test_key_goes_only_to_openrouter_by_default(self):
        from check_this import llm
        sent = []

        def fake(request, timeout):
            sent.append(request.unredirected_hdrs.get("Authorization"))
            raise llm.urllib.error.URLError("stop")

        os.environ["OPENROUTER_API_KEY"] = "secret"
        self.addCleanup(os.environ.pop, "OPENROUTER_API_KEY")
        original = llm.urllib.request.urlopen
        llm.urllib.request.urlopen = fake
        self.addCleanup(setattr, llm.urllib.request, "urlopen", original)
        self.review(Reviewer("openai", "m", None, "http://127.0.0.1:9/v1"))
        self.review(Reviewer("openai", "m"))
        self.assertEqual(sent, [None, "Bearer secret"])

    def test_deletion_only_change_is_reviewed(self):
        prompt = self.fake_codex(json.dumps(ANSWER))
        subprocess.run(["git", "checkout", "-q", "--", "."], cwd=self.repo, check=True)
        (self.repo / "tests" / "test_adult.py").unlink()
        (self.repo / "calc.py").write_text("")
        report = self.review(Reviewer("codex"))
        self.assertEqual(report["status"], "done", report)
        self.assertTrue(prompt.exists())

    def test_paths_scope_the_codex_prompt_and_symlinks_are_not_read(self):
        prompt = self.fake_codex(json.dumps(ANSWER))
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        secret = Path(outside.name) / "secret"
        secret.write_text("TOKEN\n")
        (self.repo / "link.txt").symlink_to(secret)
        job = ReviewJob("t", self.repo, self.base, "codex")
        run_review(job, Reviewer("codex"), ["calc.py"], None)
        self.assertIn(f"git diff --no-textconv {self.base} -- calc.py", prompt.read_text())
        from check_this.llm import change_text
        text, _ = change_text(self.repo, self.base, None)
        self.assertNotIn("TOKEN", text)
        self.assertIn("link.txt is a symlink", text)

    def test_parse_drops_malformed_findings(self):
        good = ANSWER["findings"][0]
        bad = [{"file": "a"}, good | {"line": True}, good | {"confidence": "sure"}, {k: v for k, v in good.items() if k != "suggestion"}]
        result = parse(json.dumps({"summary": "s", "not_checked": "", "findings": [*bad, good]}))
        self.assertEqual((len(result["findings"]), result["dropped"]), (1, 4))

    def test_cli_exit_codes_follow_the_threshold(self):
        import contextlib
        import io
        import sys
        from check_this.cli import main
        cases = [(ANSWER, "major", 1), (ANSWER, "critical", 0), (ANSWER, "never", 0),
                 ({**ANSWER, "findings": [{"file": "a"}]}, "never", 2)]
        for answer, fail_on, expected in cases:
            self.fake_codex(json.dumps(answer))
            argv = ["check-this", "--repo", str(self.repo), "review-local", "--base", self.base, "--fail-on", fail_on]
            with self.subTest(fail_on=fail_on, expected=expected), contextlib.redirect_stdout(io.StringIO()):
                old, sys.argv = sys.argv, argv
                try:
                    with self.assertRaises(SystemExit) as stopped:
                        main()
                finally:
                    sys.argv = old
                self.assertEqual(stopped.exception.code, expected)


class ReviewToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_local_tool_and_none_backend(self):
        tests = ReviewTests("test_parse_drops_malformed_findings")
        tests.setUp()
        self.addCleanup(tests.doCleanups)
        tests.fake_codex(json.dumps(ANSWER))
        for options in ({"run_tests": False}, {"reviewer": Reviewer("none")}):
            names = {t.name for t in await server(tests.repo, **options).list_tools()}
            self.assertNotIn("review_local", names)
        self.assertNotIn("check_job", {t.name for t in await server(tests.repo, run_tests=False).list_tools()})
        mcp = server(tests.repo)
        started = (await mcp.call_tool("review_local", {"base": tests.base})).structured_content
        for _ in range(100):
            report = (await mcp.call_tool("check_job", {"job": started["job"]})).structured_content
            if report["status"] != "running":
                break
            await asyncio.sleep(0.1)
        self.assertEqual(report["status"], "done", report)
        self.assertEqual(report["kind"], "review")
        self.assertEqual(len(report["findings"]), 2)
