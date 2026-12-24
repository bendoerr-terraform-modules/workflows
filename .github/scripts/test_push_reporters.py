"""Pins how lint.yml's reviewdog jobs report on each event (workflows#58).

On a push, reviewdog's github-pr-review reporter has no pull request to post to.
It prints "this is not PullRequest build." and exits 0 without reading its
input, so every reviewdog job was green on main by construction. Push now uses
the local reporter with nofilter: it reads the whole tree, prints every result
and exits by fail_level. github-annotations was rejected because reviewdog fails
any step with 10 or more results, whatever fail_level says
(comment_writer.go Flush, reportNum > 9, v0.21.0 to v0.21.3).

A job listed in DEBT_JOBS carries findings on some caller's main. It still
gates pull requests, but on push its reviewdog step continues on error and a
summary step says findings are present. Drop it from DEBT_JOBS, and the
continue-on-error and summary step from lint.yml, when its issue closes.
"""
import pathlib
import unittest

import yaml

LINT_YML = pathlib.Path(__file__).resolve().parents[1] / "workflows" / "lint.yml"

# Pull-request fail_level per reviewdog job. Push uses the same value unless
# PUSH_FAIL_LEVEL names the job.
PR_FAIL_LEVEL = {
    "tflint": "error",
    "trivy": "error",
    "golangci-lint": "error",
    "golangci-lint-matrix": "error",
    "prettier": "error",
    "actionlint": "error",
    "misspell": "none",
    "alex": "none",
    "markdownlint": "none",
}

# Push fail_level where it must differ from the pull-request one to gate the
# same files. prettier: on push the action runs `prettier --check`, which
# reports an unformatted file as a reviewdog WARNING, so `error` passes it. On a
# pull request the same file arrives as a suggester diff (UNKNOWN severity),
# which `error` fails. Found on fargate-on-demand's main (styles.css).
PUSH_FAIL_LEVEL = {"prettier": "warning"}

# Job id -> the issue that keeps it report-only on push. golangci-lint and
# tflint: the only jobs that failed at their fail_level on a push of some
# caller's main in the push bench (2026-12-24, 14 subjects); golangci-lint-matrix
# was clean on every leg. trivy: clean on every main, but its version and its
# rules both float (it installs the latest trivy and downloads its checks at
# scan time), so a new upstream rule would redden every caller at once.
DEBT_JOBS = {
    "golangci-lint": "#49",
    "tflint": "#53",
    "trivy": "#72",
}

STEP_ID = "lint"
REPORTER = "${{ github.event_name == 'pull_request' && 'github-pr-review' || 'local' }}"
FILTER_MODE = "${{ github.event_name == 'pull_request' && 'file' || 'nofilter' }}"
PUSH_ONLY = "${{ github.event_name != 'pull_request' }}"
PACKAGE_JSON = (
    "printf '{\\n  \"devDependencies\": {\\n    \"prettier\": \"3.3.3\"\\n  }\\n}\\n'"
    " > package.json"
)


def load_jobs():
    return yaml.safe_load(LINT_YML.read_text())["jobs"]


def reviewdog_step(job):
    """Return (index, step) of the job's single step that sets a reviewdog reporter."""
    hits = [(i, s) for i, s in enumerate(job.get("steps", []))
            if "reporter" in (s.get("with") or {})]
    if len(hits) != 1:
        raise AssertionError(f"expected 1 reporter step, found {len(hits)}")
    return hits[0]


class PushReporters(unittest.TestCase):
    def setUp(self):
        self.jobs = load_jobs()
        self.rd = {name: job for name, job in self.jobs.items()
                   if any("reporter" in (s.get("with") or {}) for s in job.get("steps", []))}

    def test_every_reporter_step_is_listed(self):
        self.assertEqual(set(self.rd), set(PR_FAIL_LEVEL))

    def test_reporter_switches_on_event(self):
        for name, job in self.rd.items():
            with self.subTest(job=name):
                self.assertEqual(reviewdog_step(job)[1]["with"]["reporter"], REPORTER)

    def test_filter_mode_switches_on_event(self):
        for name, job in self.rd.items():
            with self.subTest(job=name):
                self.assertEqual(reviewdog_step(job)[1]["with"]["filter_mode"], FILTER_MODE)

    def test_fail_level_per_event(self):
        for name, job in self.rd.items():
            pr = PR_FAIL_LEVEL[name]
            want = pr if name not in PUSH_FAIL_LEVEL else (
                "${{ github.event_name == 'pull_request' && '%s' || '%s' }}" % (pr, PUSH_FAIL_LEVEL[name]))
            with self.subTest(job=name):
                self.assertEqual(reviewdog_step(job)[1]["with"]["fail_level"], want)

    def test_no_job_is_pr_only(self):
        for name, job in self.rd.items():
            with self.subTest(job=name):
                self.assertNotIn("event_name", str(job.get("if", "")))

    def test_reviewdog_step_has_id(self):
        for name, job in self.rd.items():
            with self.subTest(job=name):
                self.assertEqual(reviewdog_step(job)[1].get("id"), STEP_ID)

    def test_debt_jobs_report_only_on_push(self):
        for name, job in self.rd.items():
            i, step = reviewdog_step(job)
            with self.subTest(job=name):
                if name not in DEBT_JOBS:
                    self.assertNotIn("continue-on-error", step)
                    continue
                self.assertEqual(step.get("continue-on-error"), PUSH_ONLY)
                steps = job["steps"]
                self.assertGreater(len(steps), i + 1, "no summary step after the reviewdog step")
                summary = steps[i + 1]
                cond = str(summary.get("if", ""))
                self.assertIn("github.event_name != 'pull_request'", cond)
                self.assertIn(f"steps.{STEP_ID}.outcome == 'failure'", cond)
                run = summary.get("run", "")
                self.assertIn(DEBT_JOBS[name], run)
                self.assertIn('>> "$GITHUB_STEP_SUMMARY"', run)

    def test_debt_summary_reads_outcome(self):
        # Under continue-on-error a failed step's conclusion is success; only
        # outcome says it failed.
        self.assertNotIn(f"steps.{STEP_ID}.conclusion", LINT_YML.read_text())

    def test_package_json_is_prettier_formatted(self):
        steps = self.jobs["prettier"]["steps"]
        create = [s for s in steps if s.get("name") == "create package.json"]
        self.assertEqual(len(create), 1)
        self.assertIn(PACKAGE_JSON, create[0]["run"])


if __name__ == "__main__":
    unittest.main()
