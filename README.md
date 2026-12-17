# workflows

Reusable [`workflow_call`](https://docs.github.com/actions/using-workflows/reusing-workflows)
GitHub Actions workflows for the **bendoerr-terraform-modules** org.

Consolidates the per-repo workflow files (`lint.yml`, `pr-label.yml`, `dependency-review.yml`,
`scorecard.yml`, …) that were copy-pasted and drifting across the module repos. Callers pin a
version and pass per-repo variation via `inputs` + `secrets: inherit`.

> Rollout in progress. See the proposal for the staged plan (canary first, fan-out after).

## sandbox-lock action

`.github/actions/sandbox-lock` — a cross-repo reader/writer lock on the shared sandbox AWS account
(`234656776442`). GitHub concurrency groups are repository-scoped, so `concurrency: sandbox-test` never
serialised terratest against the nuke. Terratest lanes take this lock as `reader`; the nuke's `no-dry-run` job as
`writer`. Place `acquire` after `configure-aws-credentials` and `release` in a step with `if: always()`. Verdicts:
`0` acquired/released · `1` TIMED OUT (names the holders) · `2` LOCK UNREADABLE (the store failed, not a held lock) ·
`3` LEASE LOST (the job ran partly unprotected) · `64` USAGE.

## Egress self-test

`egress-selftest.yml` checks on real runners that `egress-policy: block` does what it says: an allowed host answers
every time, an unlisted host doesn't, and a raw IP address is refused. Harden Runner stays green when it fails to
block, so nothing else would show it.

- It runs weekly and on every PR that changes a workflow. `self-lint` keeps all Harden Runner pins at one version, so
  the version it tests is the one callers get.
- **A red run means that callers' `block` may not hold.** Don't merge or release on it. It isn't a required check,
  because its path filter would leave other PRs waiting for it.
- GitHub picks the cloud, and about one runner in five is AWS. The run warns when it had none. Re-run it before a
  release, as Harden Runner has failed on AWS only.
- It runs on Linux only. On GitHub's macOS runners, which `codeql.yml` uses for Swift, Harden Runner only audits and
  never blocks.
- It can't show a block that was lost in another job. When the lookup of any allowed host fails while a job starts,
  Harden Runner drops the whole block, and the job stays green (step-security/harden-runner#722).
- It doesn't test traffic from Docker containers.

## Weekly upkeep

`upkeep.yml` keeps at most two issues open here, and closes each one when it's over:

- **Unreleased changes:** something callers get was merged after the last release.
- **Egress block lost:** a job in one of the org's public repos ran without its egress block and stayed green. It reads
  the newest finished run per workflow and event, so a block that was lost once earlier in the week can slip past.
  Logs that have expired are counted and named, not taken as clean. One known limit: a run that fails early can skip
  the job that lost its block and still read as clean.
