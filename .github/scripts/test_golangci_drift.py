import pathlib
import unittest

from golangci_drift import (DRIFT_WORKFLOW, PINNED_INPUTS, PRECONDITION, TITLE_PREFIX,
                            coalesce_problems,
                            is_behind, issue_body, issue_title,
                            parse_version, pinned_default, plan_action,
                            select_ours, survivor_and_extras)

LINT = """
on:
  workflow_call:
    inputs:
      golangci_lint_version:
        type: string
        default: "v2.15.0"
"""

NO_INPUT = """
on:
  workflow_call:
    inputs:
      something_else:
        type: string
        default: "x"
"""

EMPTY_DEFAULT = """
on:
  workflow_call:
    inputs:
      golangci_lint_version:
        type: string
        default: ""
"""


class ParseVersion(unittest.TestCase):
    def test_parse_ok(self):
        self.assertEqual(parse_version("v2.15.0"), (2, 15, 0))
        self.assertEqual(parse_version("2.12.2"), (2, 12, 2))

    def test_parse_rejects_prerelease(self):
        for tag in ("v2.16.0-rc.1", "", "latest"):
            with self.subTest(tag=tag):
                with self.assertRaises(ValueError):
                    parse_version(tag)


class PinnedDefault(unittest.TestCase):
    def test_pinned_default_reads_lint_yml(self):
        self.assertEqual(pinned_default(LINT), "v2.15.0")

    def test_pinned_default_missing_raises(self):
        for text in (NO_INPUT, EMPTY_DEFAULT):
            with self.subTest(text=text):
                with self.assertRaises(KeyError):
                    pinned_default(text)

    def test_pinned_default_real_file(self):
        real = pathlib.Path(__file__).resolve().parents[1] / "workflows" / "lint.yml"
        parse_version(pinned_default(real.read_text()))


class IsBehind(unittest.TestCase):
    def test_drift_minor_is_behind(self):
        self.assertTrue(is_behind((2, 15, 0), (2, 16, 0)))

    def test_drift_patch_is_not_behind(self):
        self.assertFalse(is_behind((2, 15, 0), (2, 15, 3)))

    def test_drift_major_is_behind(self):
        self.assertTrue(is_behind((2, 15, 0), (3, 0, 0)))

    def test_drift_ahead_is_not_behind(self):
        self.assertFalse(is_behind((2, 16, 0), (2, 15, 0)))


class IssueText(unittest.TestCase):
    def test_issue_body_has_precondition(self):
        body = issue_body("v2.15.0", "v3.0.0")
        self.assertIn(PRECONDITION, body)
        self.assertIn(DRIFT_WORKFLOW, body)
        self.assertIn("v2.15.0", body)
        self.assertIn("v3.0.0", body)

    def test_issue_title_control(self):
        forced = issue_title("v2.12.2", "v2.15.0", True)
        self.assertTrue(forced.startswith(TITLE_PREFIX))
        self.assertTrue(forced.endswith("[control run]"))
        self.assertNotIn("control", issue_title("v2.12.2", "v2.15.0"))


class PlanAction(unittest.TestCase):
    def test_plan_action_none(self):
        self.assertEqual(plan_action(False, []), ("none", None))

    def test_plan_action_create(self):
        self.assertEqual(plan_action(True, []), ("create", None))

    def test_plan_action_edits_existing(self):
        self.assertEqual(plan_action(True, [12, 9]), ("edit", 9))

    def test_plan_action_closes_stale(self):
        self.assertEqual(plan_action(False, [7]), ("close", 7))


ISSUES = [
    {"number": 5, "title": "golangci-lint pin drift: v2.15.0 → v2.16.0"},
    {"number": 8, "title": "golangci-lint pin drift: v2.12.2 → v2.16.0 [control run]"},
    {"number": 9, "title": "unrelated issue"},
]


class SelectOurs(unittest.TestCase):
    def test_forced_run_touches_only_control_issues(self):
        # A control dispatch must never close or rename a real drift issue.
        self.assertEqual(select_ours(ISSUES, forced=True), [8])

    def test_unforced_run_sees_every_drift_issue(self):
        # The real cron owns all of them, so it also cleans up a leftover control issue.
        self.assertEqual(select_ours(ISSUES, forced=False), [5, 8])


class SurvivorAndExtras(unittest.TestCase):
    def test_survivor_prefers_real_issue_over_lower_control(self):
        # Control #3 must not be renamed into the real issue while real #5 is left open beside it.
        issues = [
            {"number": 3, "title": "golangci-lint pin drift: v2.12.2 → v2.16.0 [control run]"},
            {"number": 5, "title": "golangci-lint pin drift: v2.15.0 → v2.16.0"},
        ]
        self.assertEqual(survivor_and_extras(issues), (5, [3]))

    def test_survivor_lowest_when_all_same_kind(self):
        issues = [
            {"number": 12, "title": "golangci-lint pin drift: a → b"},
            {"number": 9, "title": "golangci-lint pin drift: a → b"},
        ]
        self.assertEqual(survivor_and_extras(issues), (9, [12]))

    def test_survivor_none(self):
        self.assertEqual(survivor_and_extras([]), (None, []))


COALESCE_OK = """
on:
  workflow_call:
    inputs:
      golangci_lint_version:
        type: string
        default: "v2.15.0"
jobs:
  a:
    steps:
      - with:
          golangci_lint_version: ${{ inputs.golangci_lint_version || 'v2.15.0' }}
"""


class Coalesce(unittest.TestCase):
    def test_coalesce_match_is_clean(self):
        self.assertEqual(coalesce_problems(COALESCE_OK, ("golangci_lint_version",)), [])

    def test_coalesce_mismatch_is_reported(self):
        # Planted half-done bump: the default moved, the fallback did not.
        text = COALESCE_OK.replace("|| 'v2.15.0'", "|| 'v2.12.2'")
        problems = coalesce_problems(text, ("golangci_lint_version",))
        self.assertEqual(len(problems), 1)
        self.assertIn("v2.12.2", problems[0])

    def test_bare_reference_is_reported(self):
        # An explicit "" from a caller would unpin a bare reference (workflows#27).
        text = COALESCE_OK.replace(" || 'v2.15.0'", "")
        self.assertEqual(len(coalesce_problems(text, ("golangci_lint_version",))), 1)

    def test_real_lint_yml_coalesces_every_pinned_input(self):
        real = pathlib.Path(__file__).resolve().parents[1] / "workflows" / "lint.yml"
        self.assertEqual(coalesce_problems(real.read_text(), PINNED_INPUTS), [])


if __name__ == "__main__":
    unittest.main()
