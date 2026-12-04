# check-this

check-this is a Python MCP server and CLI. The MCP server gives a host model tools to review a Git change. The CLI publishes CI measurements to a GitHub pull request and sets a release status from an operator policy. `README.md` describes the MCP tools, the CLI commands, and the self-hosted release gate. `docs/release.md` describes the CI controller setup.

`CLAUDE.md` is a symlink to this file. Edit `AGENTS.md` only.

## Commands

The tests need Git 2.41 or newer on `PATH`. In a fresh clone, the first `uv sync` and the first command with `--group measure` need network access to download Python and dependencies.

    uv sync --locked                                            # install
    uv run --locked python -m unittest discover -s tests -v    # all tests, as CI runs them (about 1 minute, no network)
    uv run --locked python -m unittest discover -s tests -p test_gate.py   # one test module
    uv run --locked check-this --help                           # list CLI commands
    uv build                                                    # sdist and wheel

The release gate measures with pytest and coverage, not unittest. Run the same measurement locally (about 1 minute):

    uv run --locked --group measure python -m coverage run --source=src/check_this -m pytest -p no:cacheprovider tests
    uv run --locked --group measure python -m coverage report --precision=2

The `begin`, `publish`, `enforce`, and `approve` commands, and the `approve_pr` MCP tool that `--policy` enables, write to GitHub through `gh-axi`. Do not run them against a real repository. The `review-local` command and the `review_local` MCP tool send repository code to a model provider through Codex or an API key, which can cost money. Do not run them with a real backend. The tests replace the GitHub transport, `codex`, and the HTTP endpoint.

## Layout

- `src/check_this/__init__.py`: the stdio MCP server (`server()`), its review tools, and the Git helpers `output()` and `run()`.
- `src/check_this/cli.py`: argument parsing, and the `review-local` command.
- `src/check_this/gate.py`: the `Policy` and `Evidence` models and the gate decision.
- `src/check_this/metrics.py`: JUnit and Cobertura parsing, and the `begin`, `publish`, and `verify-artifacts` commands.
- `src/check_this/github.py`: GitHub API calls through `gh-axi`.
- `src/check_this/mutation.py`: the `check_mutations` mutation tester and the background job store.
- `src/check_this/llm.py`: the model review behind `review_local` and `review-local`.
- `tests/fixture.py`: builds the Git repository that `tests/test_review.py` and the host-model evaluation use. `tests/evaluation.xml` holds the evaluation questions and expected answers.
- `.github/check-this/policy.json`: the release policy for this repository. `examples/policy.json`: the sample policy that `docs/release.md` and `tests/test_gate.py` read.
- `.mcp.json`: starts the review server from this checkout.

## Rules

- Check a change locally before you push, because each push starts CI. Through the check-this MCP server, call `check_mutations` for changed Python lines and `review_local` for a model review, then poll `check_job`. Without MCP, run `uv run --locked check-this review-local`. Add a test for each survivor that shows untested behavior, and fix each confirmed finding.
- Keep source compatible with Python 3.14. `.python-version` selects 3.15 for local work and builds, but `requires-python` is `>=3.14` and CI tests both versions.
- `.github/check-this/policy.json` requires at least 63 passing tests, zero skipped tests, and at least 85% line coverage. A PR that deletes or skips tests, or adds untested code, can fail the gate.
- `release-gate.yml` runs from the default branch with App credentials. It must never run code from the candidate checkout (`merge`), and it must never call `approve`.
- Open PRs from a branch in this repository. The release gate skips PRs from forks, so a fork PR gets no `check-this/release` status.
- Pin each GitHub Action to a commit SHA with a version comment. Keep the uv version (`0.13.12`) the same in the three `setup-uv` steps, and inside the `required-version` and `uv_build` ranges in `pyproject.toml`. Dependabot proposes monthly grouped updates for uv packages and Actions.
- `README.md` states the server limits: four retained snapshots, 8 MiB per snapshot, and a 16,000-character page in `review_source`, where a longer line continues on the next page. Update `README.md` when you change `LIMIT`, `PAGE`, or the snapshot count in `src/check_this/__init__.py`.
- Do not put `tests/evaluation.xml` in a host model's context during an evaluation. It holds the expected answers.
