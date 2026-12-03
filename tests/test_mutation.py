import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import asyncio

from check_this import server
from check_this.mutation import Jobs, changed_lines, mutation_points


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class MutationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "T")
        (self.repo / "calc.py").write_text("def clamp(x, hi):\n    return hi if x > hi else x\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom calc import clamp\n\n"
            "class T(unittest.TestCase):\n    def test_clamp(self):\n        self.assertEqual(clamp(5, 3), 3)\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def change(self, test_body):
        with open(self.repo / "calc.py", "a") as f:
            f.write("\n\ndef is_adult(age):\n    return age >= 18\n")
        (self.repo / "tests" / "test_adult.py").write_text(
            "import unittest\nfrom calc import is_adult\n\nclass A(unittest.TestCase):\n"
            f"    def test_adult(self):\n{test_body}")

    def run_job(self):
        jobs = Jobs()
        started = jobs.start(self.repo, self.base, None, 2, None, "unittest", 100)
        job = jobs.get(started["job"])
        deadline = time.time() + 120
        while job.status == "running" and time.time() < deadline:
            time.sleep(0.2)
        report = job.report()
        self.assertEqual(report["status"], "done", report)
        return report

    def test_changed_lines_skip_tests_and_include_untracked_files(self):
        self.change("        self.assertTrue(is_adult(30))\n")
        (self.repo / "new.py").write_text("X = 1\nY = 2\n")
        self.assertEqual(changed_lines(self.repo, self.base), {"calc.py": {3, 4, 5, 6}, "new.py": {1, 2, 3}})

    def test_weak_test_leaves_the_boundary_mutants_alive(self):
        self.change("        self.assertTrue(is_adult(30))\n")
        report = self.run_job()
        alive = {(s["line"], s["mutation"]) for s in report["survivors"]}
        self.assertIn((6, "GtE -> Gt"), alive)
        self.assertIn((6, "18 -> 19"), alive)
        self.assertEqual(report["survivors"][0]["function"], "is_adult")

    def test_boundary_test_kills_the_mutants(self):
        self.change("        self.assertTrue(is_adult(18))\n        self.assertFalse(is_adult(17))\n")
        report = self.run_job()
        self.assertEqual(report["survivors"], [])
        self.assertEqual(report["score"], 1.0)

    def test_annotations_and_docstrings_are_not_mutated(self):
        source = 'def f(x: int = 1) -> int:\n    """Doc 2."""\n    return x\n'
        self.assertEqual([p.description for p in mutation_points(source, {1, 2, 3})], ["1 -> 2", "delete return"])


class MutationToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_start_and_report_a_job(self):
        case = MutationTests("test_weak_test_leaves_the_boundary_mutants_alive")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.change("        self.assertTrue(is_adult(30))\n")
        names = {t.name for t in await server(case.repo, run_tests=False).list_tools()}
        self.assertNotIn("check_mutations", names)
        mcp = server(case.repo)
        started = await mcp.call_tool("check_mutations", {"base": case.base, "runner": "unittest", "workers": 2})
        self.assertFalse(started.is_error, started.content)
        job = started.structured_content["job"]
        for _ in range(600):
            report = (await mcp.call_tool("check_job", {"job": job})).structured_content
            if report["status"] != "running":
                break
            await asyncio.sleep(0.2)
        self.assertEqual(report["status"], "done", report)
        self.assertIn("GtE -> Gt", {s["mutation"] for s in report["survivors"]})
        with self.assertRaisesRegex(Exception, "Unknown mutation job"):
            await mcp.call_tool("check_job", {"job": "missing"})
