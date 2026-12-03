# check-this

Review Git changes through MCP and approve GitHub pull requests from measured CI results. The CLI also checks the actual merged source and artifact before deployment. Model-generated findings are advisory. The approval decision reads the operator policy and authenticated GitHub evidence.

## Install

Run `uv sync --locked` in this checkout. Use `uv run --locked check-this --help` to list commands. To install the CLI outside this checkout, build with `uv build` and install the generated wheel. Builds use Python 3.15. The minimum runtime is Python 3.14, the system Python on Ubuntu 26.04 LTS. The stdio server supports MCP revision `2026-07-28`. check-this runs on macOS and Linux. It does not support Windows, because it waits on command pipes with `select`, and the server stops at startup on Windows. The review tools need Git 2.41 or newer, and the server stops at startup with an older Git. GitHub operations use `gh-axi` and its authenticated `gh` dependency. `review_pr` calls `gh api` directly, because `gh-axi` decodes output as UTF-8 and loses bytes that are not valid UTF-8. The release commands target github.com.

## Production integration

Follow the [release setup](docs/release.md) to connect a controlled CI runner, a dedicated GitHub App, branch protection, and your deployment job. The [example policy](examples/policy.json) shows integer thresholds. Replace its repository, App ID, and example thresholds with values for the service.

| Operation | Result |
| --- | --- |
| `begin`, `publish` | Open a measurement attempt and publish its CI results. |
| `gate` | Print each threshold, observed value, source, and reason for a block. |
| `enforce`, `approve` | Update the required merge status and submit a head-pinned PR approval after a passing evaluation. |
| `release` | Check fresh metrics, merged source tree, and deployment artifact SHA-256. |
| `verify-artifacts` | Recompute the file-derived metrics and digests from retained reports. |

The decision commands return exit code 0 on pass, 1 on policy block, and 2 on input or provider errors. A CI job must require exit code 0 to proceed.

## Connect a host

Add this entry to a stdio MCP client. Replace both paths with absolute paths. The first path selects this installation. The second selects the checkout to review. Use a trusted local checkout with Git and uv installed.

```json
{
  "mcpServers": {
    "check-this": {
      "command": "uv",
      "args": ["run", "--locked", "--directory", "/path/to/check-this", "check-this", "--repo", "/path/to/checkout"]
    }
  }
}
```

To enable `gate_pr` and `approve_pr`, append `"--policy", "/absolute/path/to/trusted-policy.json"` to the launch arguments. The operator selects the repository and thresholds at startup. MCP callers supply the PR number. They can also supply `expected_merge` and `expected_run_url` to require an exact tested merge commit and CI run.

Ask the host to **review my current branch against main with check-this**. For clients that expose MCP prompts, select `code_review`, enter the target, and supply the intended behavior if known.

| Target | Tool and example arguments |
| --- | --- |
| Single commit, including a root or merge commit | `review_git {"kind":"commit","head":"HEAD"}` compares the first parent. |
| Feature branch | `review_git {"kind":"branch","base":"main","head":"topic"}` compares from the merge base. |
| Two exact revisions | `review_git {"kind":"range","base":"v1","head":"v2"}` compares the endpoints. |
| Index or tracked working changes | `review_git {"kind":"staged"}` or `review_git {"kind":"unstaged"}`. Untracked files require a supplied patch. |
| GitHub pull request | `review_pr {"repository":"owner/repo","number":42}` requires an authenticated `gh` on the server PATH and GitHub read access. |
| Change from another provider | Pass unified diff text to `review_patch`. |

## Review evidence

1. Open the change and retain its snapshot ID. Local commit comparisons also return the exact base and head commit IDs.
2. Call `review_files` to enumerate the snapshot. Call `review_read` on each relevant section. Follow each tool's `next_offset` until it returns null.
3. Use `review_search` to find a changed symbol's callers and tests in a local commit. It returns path, line, and text records, and it lists matching binary files in `binary_files`. Continue the text matches at `next_offset` and the binary files at `next_binary_offset`. Use `review_source` at that same commit to inspect the contract. For a path that is not valid UTF-8, pass the returned `path_hex` to `review_source` in place of `path`. For PRs and supplied patches, use a matching local revision or the host's provider tools for surrounding source.
4. Report introduced defects with the trigger, effect, and changed line. State which behavior or files the evidence did not cover.

Each process retains the four most recently opened distinct snapshots. A snapshot can contain up to 8 MiB of diff. Reopen an evicted snapshot to read it again.

Text with a NUL byte or bytes that are not valid UTF-8 is escaped, and the result marks it with `escaped: true`. In escaped text, `\\` is one backslash and `\xNN` is one byte that is NUL or not valid UTF-8, so the text maps back to exactly one byte string. Other text is returned unchanged. The tools escape each diff section, each search match, and each `review_source` page on its own. A path that is not valid UTF-8 is shown escaped and also returned as `path_hex`.

A Git binary diff supplies metadata only. For local commits, the review tools ignore `.gitattributes` from the reviewed change, so Git detects binary files from their content. Git checks only the start of a file for a NUL byte. `review_files` marks a section with `binary: true` when Git reports a binary file or when the section contains a NUL byte. A change of file mode alone shows no content. `review_pr` and `review_patch` keep the supplied diff as it is, so compare the exact commits locally with `review_git` when the evidence must not depend on attributes.

`review_source` reads a committed blob by default. With `source: "index"` it reads the staged blob, and with `source: "worktree"` it reads a tracked file on disk. Use these to read the new side of a staged or unstaged binary change. `binary: true` means that the file has a NUL byte anywhere. `review_source` streams the file, so it can read files of any size, one page at a time. It returns a line longer than 16,000 characters in parts. Continue at `next_line` and `next_column`. Columns count bytes. `review_search` streams Git's output in the same way, so a search with any number of matches returns pages. Plain unified diffs without Git file headers appear as a single section. The MCP host receives each page it requests.

## Test local changes with mutation testing
`check_mutations` checks whether the tests detect a change to the Python lines that a branch adds, before a push. It changes one operator, constant, or statement at a time on the lines added since the merge base with the upstream branch, including uncommitted and untracked files. Then it runs the tests that execute that line. A mutant that the tests do not detect survives. The tool skips test files, type annotations, and docstrings.

The server registers `check_mutations` and `check_job` by default. Clients ask before each call, because the tool executes repository code. Use it only on your own changes. To review a checkout of changes from another author, start the server with `--review-only`, which leaves out both tools and `review_local`. Text in an untrusted checkout could direct Codex to read and report other files.

1. Call `check_mutations`. Pass `base` to compare from another commit, and `paths` to narrow the files. It returns a job ID at once.
2. Call `check_job` with that ID until `status` is not `running`.
3. Add a test for each survivor that shows untested behavior. Some survivors are equivalent: the change cannot alter behavior.

The tool runs the tests in temporary copies of the worktree, so it executes repository code. It uses `.venv/bin/python` when the repository has one, and pytest when the repository configures pytest. It runs each test once under coverage to map changed lines to tests. Install coverage in the test environment for that map. Without coverage, each mutant runs every test.

## Review local changes with a model
`review_local` asks a model to review the changes since the merge base with the upstream branch, including uncommitted and untracked files. It returns a summary, findings ranked by severity, and what the model did not check. Each finding has the file, line, category, confidence, explanation, and a suggested fix. `on_changed_line` is false when a finding cites a line that the change did not add. Model findings are advisory. Confirm each one at the cited line.

1. Call `review_local`. Pass `base`, `paths`, or `focus` to narrow it. It returns a job ID at once.
2. Call `check_job` with that ID until `status` is not `running`.

The operator selects the backend when the server starts:

| Option | Backend |
| --- | --- |
| `--reviewer codex` (default) | Runs `codex exec` in a read-only sandbox in the checkout. Codex reads the diff, callers, and tests itself, and it can run read-only commands to check a finding. It uses the model and account in the Codex configuration. |
| `--reviewer openai` | Sends the diff with 25 lines of context to an OpenAI-compatible `/chat/completions` endpoint. Set `--reviewer-model`. `--reviewer-url` defaults to OpenRouter. `--reviewer-key-env` names the variable with the API key. It defaults to `OPENROUTER_API_KEY`, which is sent only to OpenRouter. For a local server, pass its URL, for example `http://localhost:11434/v1`. |
| `--reviewer none` | Leaves out `review_local`. `--review-only` also leaves it out. |

`--reviewer-model` and `--reviewer-effort` select the model and reasoning effort for either backend. Both backends send repository code to the model provider. The Codex read-only sandbox blocks writes but not reads, so Codex can read other files that your user account can read.

To review before each push without an MCP host, add this to `.git/hooks/pre-push`:

```sh
#!/bin/sh
exec uv run --locked --directory /path/to/check-this check-this --repo "$PWD" review-local
```

The hook reviews the current checkout against its upstream, including uncommitted changes. It does not read the refs that Git pushes, so push from the branch that is checked out. `review-local` prints the report and exits 1 when a finding is `major` or `critical`. Change the threshold with `--fail-on`. It exits 2 when the review fails, when the change is longer than the prompt limit, or when the model returns a finding that does not match the schema.

## Use check-this on this repository

This repository runs its own tools.

- `.mcp.json` starts the review server from this checkout for MCP hosts that read project configuration, such as Claude Code.
- `Measure check-this` runs the tests on each PR's tested merge without credentials. It uploads JUnit and Cobertura reports and the wheel. Measurement pins pytest below 9 until the default branch has a collector that accepts pytest 9 reports, because the gate runs the collector from the default branch.
- `check-this release gate` runs from the default branch after each measurement. It installs check-this from the default branch, then runs `begin`, `publish`, and `enforce` with the policy in `.github/check-this/policy.json`. It sets `check-this/release` on the PR head and on the tested merge. The exit status and completion time come from GitHub's record of the measurement run. A PR controls its own measurement workflow, tests, and uploaded reports, so the gate does not run `approve`. Human review of each PR stays required.

The release gate stays off until the repository has these settings:

1. A dedicated GitHub App installed on this repository with checks write, commit statuses write, pull requests read, and contents read.
2. The App ID in the repository variable `CHECK_THIS_APP_ID`. The gate replaces `app_id` in the policy with this value.
3. The App private key in the repository secret `CHECK_THIS_APP_PRIVATE_KEY`.

The gate runs only for PRs from branches in this repository. This repository uses the App `check-this-stevencarpenter`. Its credentials are in the 1Password item "check-this GitHub App".

## Verify

Run `uv run --locked python -m unittest discover -s tests -v` for the Git fixture, pagination, adapter, and stdio checks.

To evaluate a host model, create an empty directory and run `uv run --locked python tests/fixture.py /path/to/empty-directory`. Connect the server to that directory. Ask the questions in `tests/evaluation.xml` in fresh sessions. Keep the expected answers out of the model's context. Record exact matches and inspect the cited evidence for each answer.
