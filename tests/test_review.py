import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from check_this import server
from fixture import build


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        build(self.repo)
        self.mcp = server(self.repo)

    async def call(self, name, **params):
        _, result = await self.mcp.call_tool(name, params)
        return result

    async def read(self, result, section=0, offset=0):
        return await self.call("review_read", snapshot=result["snapshot"], section=section, offset=offset)

    async def test_evidence_at_exact_revision(self):
        branch = await self.call("review_git", kind="branch", base="main", head="candidate")
        root = await self.call("review_git", kind="commit", head="baseline")
        self.assertEqual(branch["base"], root["head"])
        self.assertIsNone(root["base"])
        self.assertEqual(root["sections"], 2)
        self.assertEqual(branch["sections"], 2)
        direct = await self.call("review_git", kind="range", base="main", head="candidate")
        self.assertEqual(direct["sections"], 3)
        single = await self.call("review_git", kind="commit")
        self.assertEqual(single["snapshot"], branch["snapshot"])
        files = await self.call("review_files", snapshot=branch["snapshot"])
        self.assertIn("quota.py", files["files"][0]["header"])
        self.assertIn("+    return used + request < limit", (await self.read(branch))["text"])
        matches = await self.call("review_search", revision=branch["head"], literal="allowed(")
        self.assertIn("service.py:7:", matches["matches"])
        missing = await self.call("review_search", revision=branch["head"], literal="no_such_symbol")
        self.assertEqual(missing["matches"], "")
        caller = await self.call("review_source", revision=branch["head"], path="service.py")
        self.assertIn("LIMIT = 100", caller["text"])
        self.assertIn("DENIED = 429", caller["text"])
        self.assertIsNone(caller["next_line"])

    async def test_index_and_worktree_snapshots(self):
        import subprocess
        quota = self.repo / "quota.py"
        quota.write_text("stage = 1\n")
        subprocess.run(["git", "add", "quota.py"], cwd=self.repo, check=True)
        quota.write_text("worktree = 2\n")
        staged = await self.call("review_git", kind="staged")
        working = await self.call("review_git", kind="unstaged")
        quota.write_text("")
        self.assertIn("+stage = 1", (await self.read(staged))["text"])
        self.assertIn("+worktree = 2", (await self.read(working))["text"])

    async def test_pagination_and_empty(self):
        empty = await self.call("review_patch", patch="")
        self.assertEqual(empty["sections"], 0)
        diff = "".join(f"diff --git a/{n} b/{n}\n" for n in range(51)) + "+" + "x" * 20000
        snap = await self.call("review_patch", patch=diff)
        files = await self.call("review_files", snapshot=snap["snapshot"])
        last = await self.call("review_files", snapshot=snap["snapshot"], offset=files["next_offset"])
        self.assertEqual(last["files"][0]["section"], 50)
        first = await self.read(snap, 50)
        second = await self.read(snap, 50, first["next_offset"])
        self.assertEqual(first["text"] + second["text"], diff[diff.rindex("diff --git"):])
        self.assertIsNone(second["next_offset"])

    async def test_pr(self):
        with patch("check_this.run", return_value='pr_diff:\n  number: 8\n  diff: "diff --git a/p b/p\\n+value\\n"\n') as cmd:
            snap = await self.call("review_pr", repository="org/repo", number=8)
            cmd.assert_called_once()
        self.assertTrue((await self.read(snap))["text"].endswith("+value\n"))

    async def test_stdio(self):
        exe = Path(os.sys.executable).with_name("check-this")
        async with stdio_client(StdioServerParameters(command=str(exe), args=["--repo", str(self.repo)])) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                result = await client.call_tool("review_git", {"kind": "commit"})
                self.assertEqual(result.structuredContent["sections"], 2)
                bad = await client.call_tool("review_git", {"kind": "commit", "head": "--help"})
                self.assertTrue(bad.isError)
                prompt = await client.get_prompt("code_review", {"target": "HEAD"})
                self.assertIn("HEAD", prompt.messages[0].content.text)
