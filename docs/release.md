# Enforce a measured release policy

Install the trusted build of check-this in the CI controller and deployment job. Keep the executable and operator policy outside the candidate checkout. The examples use the installed `check-this` command. Supply full lowercase Git object IDs: 64 hexadecimal characters for SHA-256 repositories or 40 for SHA-1.

## Configure the decision

1. Copy `examples/policy.json` into operator-controlled configuration. Set the target repository and branch. Set `app_id` to the numeric ID of a dedicated metrics GitHub App. Set `check_name` to the check name that `begin` and `publish` receive in `--name`. Both commands default to `check-this/metrics`.
2. Define thresholds for the service's production failure modes. Each integer metric has one inclusive minimum or maximum. The gate requires at least one passing test, zero failed tests, and a zero test-process exit code. The sample also requires zero skipped tests, at least 90% line coverage, and zero failed critical journeys. The coverage and freshness settings are examples. Calibrate them against known incidents and clean changes. `max_age_minutes` limits the evidence age for `gate`, `enforce`, and `approve`. The optional `max_release_age_minutes` sets a separate limit for `release`. Without it, `release` uses `max_age_minutes`. The gate allows 120 seconds of clock difference between the CI runner, GitHub, and the gate host.
3. Install the metrics App on the target repository with checks write, commit statuses write, and read access to the relevant repository and PR. Give the approval identity pull requests write and access to read the evidence. The approver must be eligible to review the PR. Keep write credentials in the trusted controller.
4. Require the `check-this/release` status from the trusted App on the production branch. Branch protection reads statuses on the PR head, so `begin` and `enforce` set the status on the PR head as well as on the tested merge. Enable up-to-date checks, so that the merge GitHub creates equals the merge CI tested, required reviews, and dismissal of stale approvals. Restrict bypasses. The `check-this/metrics` check reports collection success even when measurements fail policy. The required release status carries the policy outcome. [GitHub protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
5. Require the deployment job to run `release` before promotion. Give that job read access to the repository, checks, and retained artifact. Promote the exact verified bytes by digest. Keep this job and its deployment credentials outside PR control.

## Run the trusted CI controller

Serialize measurement and approval work per PR. Trigger a new attempt on changes to the head, base, policy, or test inputs. Use a unique immutable CI run URL for each attempt. The gate uses only the newest attempt for the PR. An unfinished or failed newer attempt blocks evidence from earlier attempts. Several PRs can share a head commit. Each attempt records its PR number in the check run, so each PR uses only its own attempts. The gate ignores a check run whose `external_id` does not start with `pr/<number>/`, as earlier builds wrote. After an upgrade, run `begin` and `publish` again for each open PR and for each merged PR that has not been deployed. Run the evaluator and the credentials from a trusted installation. Run candidate code in an isolated worker. Protect the test inventory, runner exit status, telemetry, and artifact handoff from changes by candidate code.

1. Obtain the repository, PR number, base SHA, head SHA, and current test merge SHA from the trusted CI event and GitHub. Open an attempt before starting tests. Save the returned numeric `check_id`.

   ```sh
   check-this begin --repository "$REPOSITORY" --number "$PR" \
     --base "$BASE" --head "$HEAD_SHA" --tested "$TESTED" --run-url "$RUN_URL" \
     --name "$CHECK_NAME"
   ```

2. Build the test merge and run the service checks against the deployable artifact. Retain the artifact, JUnit XML, Cobertura XML, and any additional integer metrics under that immutable run. Capture the actual runner exit code, including on failure, and its completion time. Recover the files by run identity in the trusted publisher. For example, a critical journey suite can produce `{"critical_journey_failures": 0}`. Set that value from the executed suite. The collector counts passed tests from JUnit testcase elements only. pytest 9 counts each unittest subtest in the suite totals but writes one testcase per test. The collector accepts suite failure, error, and skip totals above the testcases, up to the number of tests the suite declares beyond its testcases, and reports the larger totals, so a failing subtest blocks.

3. Publish the result under the dedicated App identity. The checkout must contain the tested merge and its base and head parents in that order. The publisher recomputes testcase counts, validates coverage totals against individual source lines, and records SHA-256 digests.

   ```sh
   check-this publish --repository "$REPOSITORY" --number "$PR" \
     --base "$BASE" --head "$HEAD_SHA" --tested "$TESTED" --checkout "$MERGE_CHECKOUT" \
     --check-id "$CHECK_ID" --run-url "$RUN_URL" --name "$CHECK_NAME" --measured-at "$TEST_FINISHED_AT" \
     --test-exit "$TEST_EXIT" --junit "$JUNIT" --coverage "$COVERAGE" \
     --extra-metrics "$EXTRA_METRICS" --artifact "$ARTIFACT" > evidence.json
   ```

4. Refresh the required status. If it passes, submit the PR approval. Run `enforce` on failures too so the PR shows the block. Pass the run URL of the attempt that this controller started. If `begin` failed, the evidence comes from an earlier run, and `enforce` blocks. Missing evidence, an open measurement attempt, a stale result, and a provider error all prevent approval. GitHub can retarget a PR after the final evaluation and before the approval is recorded. The `check-this/release` status on the tested merge stays the control for that case.

   ```sh
   check-this enforce --policy "$POLICY" --pr "$PR" --expect-merge "$TESTED" --expect-run-url "$RUN_URL" \
     --expect-head "$HEAD_SHA" &&
     check-this approve --policy "$POLICY" --pr "$PR" --expect-merge "$TESTED" --expect-run-url "$RUN_URL"
   ```

5. Immediately before deployment, verify the merged PR commit and the downloaded artifact. Pass the run URL of the last attempt that the controller started for the PR, not only the run that built the artifact. If that attempt failed, including a `begin` that failed, `release` blocks until CI measures the PR again. For squash merges, the commit IDs can differ. The Git tree of the deployed commit must equal the Git tree CI tested. `release` compares trees, not parents. A base change that leaves the tree unchanged, such as an empty commit, does not block. GitHub must still be able to return both commits. Retain the JSON decision beside the deployment record. A nonzero exit must block promotion.

   ```sh
   check-this release --policy "$POLICY" --pr "$PR" \
     --commit "$DEPLOY_COMMIT" --artifact "$ARTIFACT" --expect-run-url "$RUN_URL"
   ```

## Inspect a decision

Run `check-this gate --policy "$POLICY" --pr "$PR"` for a read-only pre-merge decision. The JSON identifies the policy digest, revisions, GitHub App, check run, original CI run, observed values, and failed requirements. The review body records the policy digest and threshold table. A retry checks the authenticated reviewer's latest review before submitting another approval.

To reproduce the file-derived measurements, retrieve the original reports from the recorded CI run. Obtain the evidence envelope from the authenticated check summary or the decision's `evidence.measurement`. Use all the files recorded for that run.

```sh
check-this verify-artifacts --evidence evidence.json --junit "$JUNIT" \
  --coverage "$COVERAGE" --extra-metrics "$EXTRA_METRICS" --artifact "$ARTIFACT"
```

The exit status and completion time come from the trusted runner. Additional metrics come from the supplied metrics file. The controller determines whether the tests cover the service's failure modes and whether the tested artifact produced those reports. Protect that association in the CI system. A PR approval records a point-in-time decision. GitHub binds it to the head commit. The predeployment command reevaluates evidence because the base, policy, check state, or evidence age can change afterward.
