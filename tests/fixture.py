"""Create the review evaluation repository in an empty directory."""

import subprocess
import sys
from pathlib import Path


def build(repo: Path) -> None:
    if any(repo.iterdir()):
        raise ValueError("Use an empty directory.")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Review Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")

    (repo / "quota.py").write_text(
        'def allowed(used, request, limit):\n    return used + request <= limit\n'
    )
    (repo / "service.py").write_text(
        'from quota import allowed\n\nLIMIT = 100\nDENIED = 429\n'
        '\ndef submit(used, request):\n    if not allowed(used, request, LIMIT):\n'
        '        return DENIED\n    return 202\n'
    )
    git("add", ".")
    git("commit", "-m", "Accept requests up to the quota")
    git("tag", "baseline")
    git("switch", "-c", "candidate")
    (repo / "quota.py").write_text(
        'def allowed(used, request, limit):\n    return used + request < limit\n'
    )
    (repo / "test_quota.py").write_text(
        'from quota import allowed\n\ndef test_under_limit():\n    assert allowed(25, 74, 100)\n'
    )
    git("add", ".")
    git("commit", "-m", "Refactor quota comparison")
    git("switch", "main")
    (repo / "service.py").write_text((repo / "service.py").read_text().replace("LIMIT = 100", "LIMIT = 120"))
    git("commit", "-am", "Raise quota on main")
    git("switch", "candidate")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
