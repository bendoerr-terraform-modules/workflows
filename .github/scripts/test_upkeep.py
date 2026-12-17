import io
import json
import subprocess
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import upkeep
from upkeep import (LOST, UNRELEASED, latest_tag, lost_block, newest_runs, releasable,
                    sync_issue)

REUSABLE = "name: lint\non:\n  workflow_call:\njobs: {}\n"
NOT_REUSABLE = "# compares with the workflow_call input default\nname: drift\non:\n  schedule:\n    - cron: '1 1 * * 1'\njobs: {}\n"
REVERT = "2026-12-17T13:24:30.1Z Thu, 17 Dec 2026 13:24:27 GMT:Reverted changes\n"


def zipped(**files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name + ".txt", text)
    return buf.getvalue()


def run_row(id, workflow_id=1, event="push", created="2026-12-01T00:00:00Z", status="completed",
            branch="main"):
    return {"id": id, "workflow_id": workflow_id, "event": event, "created_at": created,
            "status": status, "head_branch": branch, "html_url": f"https://example.test/{id}"}


class LatestTag(unittest.TestCase):
    def test_compares_numbers_not_text(self):
        self.assertEqual(latest_tag(["v1", "v1.9.0", "v1.10.0"]), "v1.10.0")

    def test_no_release_tag_raises(self):
        with self.assertRaises(ValueError):
            latest_tag(["v1"])


class Releasable(unittest.TestCase):
    FILES = {".github/workflows/lint.yml": REUSABLE,
             ".github/workflows/golangci-drift.yml": NOT_REUSABLE}

    def test_keeps_what_callers_get(self):
        changed = ["README.md", ".github/workflows/lint.yml", ".github/workflows/golangci-drift.yml",
                   ".github/actions/sandbox-lock/action.yml",
                   ".github/actions/sandbox-lock/test_sandbox_lock.py",
                   ".github/scripts/upkeep.py"]
        self.assertEqual(releasable(changed, self.FILES.__getitem__),
                         [".github/actions/sandbox-lock/action.yml", ".github/workflows/lint.yml"])

    def test_a_deleted_workflow_counts(self):
        def gone(path):
            raise FileNotFoundError(path)
        self.assertEqual(releasable([".github/workflows/old.yml"], gone),
                         [".github/workflows/old.yml"])


class NewestRuns(unittest.TestCase):
    def ids(self, *rows):
        return sorted(r["id"] for r in newest_runs(list(rows)))

    def test_a_pr_run_is_kept_beside_a_newer_push_run(self):
        self.assertEqual(self.ids(
            run_row(1, event="pull_request", created="2026-12-01T00:00:00Z", branch="fix"),
            run_row(2, event="push", created="2026-12-09T00:00:00Z")), [1, 2])

    def test_only_the_newest_per_workflow_and_event(self):
        self.assertEqual(self.ids(run_row(1, created="2026-12-01T00:00:00Z"),
                                  run_row(2, created="2026-12-02T00:00:00Z")), [2])

    def test_an_old_run_is_kept_when_nothing_is_newer(self):
        self.assertEqual(self.ids(run_row(1, created="2026-01-01T00:00:00Z")), [1])

    def test_a_run_in_progress_does_not_hide_the_last_finished_one(self):
        self.assertEqual(self.ids(run_row(1),
                                  run_row(2, created="2026-12-09T00:00:00Z", status="in_progress")),
                         [1])


class LostBlock(unittest.TestCase):
    def test_the_agents_line_counts(self):
        self.assertTrue(lost_block(zipped(a="fine\n", b=REVERT)))

    def test_a_script_that_mentions_it_does_not(self):
        self.assertFalse(lost_block(zipped(a='2026-12-17T13:24:30.1Z grep "Reverted changes" log\n')))

    def test_an_empty_log_is_not_a_clean_one(self):
        for blob in (b"", zipped(), zipped(a="")):
            with self.subTest(blob=blob), self.assertRaises(ValueError):
                lost_block(blob)


class FakeGh:
    """Answers `gh issue list` from a list, and records everything that writes."""

    def __init__(self, issues=()):
        self.issues = [{"number": n, "title": t} for n, t in issues]
        self.writes = []

    def __call__(self, *args):
        if args[:2] == ("issue", "list"):
            return json.dumps(self.issues)
        self.writes.append((args[1], args[2] if args[1] != "create" else None))
        return "https://github.com/o/r/issues/99\n"


class SyncIssue(unittest.TestCase):
    def sync(self, issues, title):
        gh = FakeGh(issues)
        with mock.patch.object(upkeep, "_gh", gh):
            sync_issue(UNRELEASED, title, "body")
        return gh.writes

    def test_creates(self):
        self.assertEqual(self.sync([(5, "something else")], f"{UNRELEASED} x"), [("create", None)])

    def test_edits_the_open_one(self):
        self.assertEqual(self.sync([(5, f"{UNRELEASED} old")], f"{UNRELEASED} new"), [("edit", "5")])

    def test_closes_when_there_is_nothing_to_say(self):
        self.assertEqual(self.sync([(5, f"{UNRELEASED} old")], None), [("close", "5")])

    def test_closes_a_duplicate_and_keeps_the_oldest(self):
        self.assertEqual(self.sync([(7, f"{UNRELEASED} b"), (5, f"{UNRELEASED} a")], f"{UNRELEASED} c"),
                         [("close", "7"), ("edit", "5")])

    def test_leaves_the_other_kind_alone(self):
        self.assertEqual(self.sync([(5, f"{LOST} x")], None), [])


class CheckLost(unittest.TestCase):
    """check_lost over one repo, with `gh` answered from tables."""

    LINT, OLD = ".github/workflows/lint.yml", ".github/workflows/deleted.yml"

    def check(self, runs, logs, issue_body="", started=1):
        def gh(*args):
            path = args[-1] if args[0] == "api" and "--jq" not in args else args[-3]
            if args[:2] == ("issue", "list"):
                return json.dumps([{"number": 5, "title": f"{LOST} 1 run(s)", "body": issue_body}]
                                  if issue_body else [])
            if "/jobs" in path:
                return f"{started}\n"
            if "/runs?" in path:
                # Like GitHub: newest first, cut off at per_page, with the full count.
                found = runs if "/workflows/1/" in path else [run_row(90)]
                query = dict(q.split("=") for q in path.split("?")[1].split("&"))
                if "event" in query:
                    found = [r for r in found if r["event"] == query["event"]]
                found = sorted(found, key=lambda r: r["created_at"], reverse=True)
                return json.dumps({"total_count": len(found),
                                   "workflow_runs": found[:int(query["per_page"])]})
            return json.dumps([{"id": 1, "path": self.LINT, "name": "Lint"},
                               {"id": 2, "path": self.OLD, "name": "Deleted"}])

        def gh_bytes(*args):
            answer = logs[int(args[1].split("/")[-2])]
            if isinstance(answer, int):
                raise subprocess.CalledProcessError(1, "gh", stderr=f"gh: gone (HTTP {answer})".encode())
            return answer
        with mock.patch.multiple(upkeep, _gh=gh, _gh_bytes=gh_bytes, _repos=lambda: ["tfuser"],
                                 _files_on_main=lambda repo: {self.LINT}):
            return upkeep.check_lost()

    def test_a_lost_block_is_reported(self):
        title, body, _ = self.check([run_row(1)], {1: zipped(a=REVERT)})
        self.assertEqual(title, f"{LOST} 1 run(s)")
        self.assertIn("https://example.test/1", body)

    def test_an_expired_log_is_counted_and_named_and_is_not_a_failure(self):
        title, _, read = self.check([run_row(1), run_row(2, event="pull_request")],
                                    {1: 410, 2: zipped(a="fine\n")})
        self.assertIsNone(title)
        self.assertIn("1 with expired logs: tfuser/Lint (push)", read)

    def test_an_expired_log_keeps_its_run_in_the_issue(self):
        title, body, _ = self.check([run_row(1), run_row(2, event="pull_request")],
                                    {1: 410, 2: zipped(a="fine\n")},
                                    issue_body="- tfuser: https://example.test/1 (push, x)\n")
        self.assertEqual(title, f"{LOST} 1 run(s)")
        self.assertIn("https://example.test/1", body)

    def test_run_11_in_the_issue_does_not_keep_run_1(self):
        title, _, _ = self.check([run_row(1), run_row(2, event="pull_request")],
                                 {1: 410, 2: zipped(a="fine\n")},
                                 issue_body="- tfuser: https://example.test/11 (push, x)\n")
        self.assertIsNone(title)

    def test_a_newer_clean_run_clears_it(self):
        title, _, _ = self.check(
            [run_row(1), run_row(2, created="2026-12-09T00:00:00Z")], {2: zipped(a="fine\n")},
            issue_body="- tfuser: https://example.test/1 (push, x)\n")
        self.assertIsNone(title)

    def test_a_busy_schedule_does_not_push_a_reported_pr_run_out(self):
        nightly = [run_row(100 + n, event="schedule", created=f"2026-12-{1 + n // 24:02}T{n % 24:02}:00:00Z")
                   for n in range(150)]
        pr = run_row(1, event="pull_request", created="2026-11-01T00:00:00Z")
        logs = {249: zipped(a="fine\n")}
        for answer in (410, zipped(a=REVERT)):
            with self.subTest(answer=answer):
                title, body, _ = self.check([*nightly, pr], {**logs, 1: answer},
                                            issue_body="- tfuser: https://example.test/1 (pull_request, x)\n")
                self.assertEqual(title, f"{LOST} 1 run(s)")
                self.assertIn("https://example.test/1 ", body)

    def test_an_unfinished_pr_run_does_not_hide_the_reported_one(self):
        nightly = [run_row(100 + n, event="schedule", created=f"2026-12-{1 + n // 24:02}T{n % 24:02}:00:00Z")
                   for n in range(150)]
        reported = run_row(1, event="pull_request", created="2026-11-01T00:00:00Z")
        for status, log in (("in_progress", None), ("completed", 404)):  # 404: it never started
            newer = run_row(2, event="pull_request", created="2026-12-07T00:00:00Z", status=status)
            with self.subTest(status=status):
                title, body, _ = self.check(
                    [*nightly, newer, reported],
                    {249: zipped(a="fine\n"), 1: zipped(a=REVERT), 2: log}, started=0,
                    issue_body="- tfuser: https://example.test/1 (pull_request, x)\n")
                self.assertEqual(title, f"{LOST} 1 run(s)")
                self.assertIn("https://example.test/1 ", body)

    def test_any_other_error_is_a_failure(self):
        for code in (403, 404, 502):
            with self.subTest(code=code), self.assertRaises(subprocess.CalledProcessError):
                self.check([run_row(1)], {1: code})

    def test_a_run_that_never_started_gives_way_to_the_one_before(self):
        # GitHub answers 404 after a broken workflow file, and an empty zip when the run
        # was cancelled before its first job.
        for log in (404, zipped()):
            with self.subTest(log=log):
                title, body, read = self.check(
                    [run_row(1), run_row(2, created="2026-12-09T00:00:00Z")],
                    {1: zipped(a=REVERT), 2: log}, started=0)
                self.assertEqual(title, f"{LOST} 1 run(s)")
                self.assertIn("https://example.test/1 ", body)
                self.assertIn("1 runs in 1 repos", read)

    def test_a_run_cancelled_halfway_is_not_a_clean_one(self):
        cut = dict(run_row(2, created="2026-12-09T00:00:00Z"), conclusion="cancelled")
        title, body, read = self.check([run_row(1), cut], {1: zipped(a=REVERT), 2: zipped(a="fine")})
        self.assertEqual(title, f"{LOST} 1 run(s)")
        self.assertIn("https://example.test/1 ", body)
        self.assertIn("1 runs in 1 repos", read)

    def test_a_run_cancelled_halfway_that_lost_its_block_is_reported(self):
        cut = dict(run_row(1), conclusion="cancelled")
        _, body, _ = self.check([cut], {1: zipped(a=REVERT)})
        self.assertIn("https://example.test/1 ", body)

    def test_an_empty_log_from_a_run_that_started_is_a_failure_and_names_it(self):
        with self.assertRaisesRegex(ValueError, "https://example.test/1: the log is empty"):
            self.check([run_row(1)], {1: zipped()}, started=1)

    def test_a_workflow_that_is_not_on_main_is_not_read(self):
        _, _, read = self.check([run_row(1)], {1: zipped(a="fine\n")})  # run 90 has no log here
        self.assertIn("1 runs in 1 repos", read)


class Main(unittest.TestCase):
    def run_main(self, **patches):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.multiple(upkeep, **patches), redirect_stdout(out), redirect_stderr(err):
            rc = upkeep.main([])
        return rc, out.getvalue() + err.getvalue()

    def test_one_failed_check_closes_nothing_and_the_other_still_runs(self):
        synced = []

        def broken():
            raise RuntimeError("HTTP 502")
        rc, text = self.run_main(check_unreleased=broken, check_lost=lambda: (None, "", "3 runs read"),
                                 sync_issue=lambda prefix, *a: synced.append(prefix),
                                 _gh=lambda *a: "262 of 1000\n")
        self.assertEqual((rc, synced), (2, [LOST]))
        self.assertIn("NOT MEASURED", text)

    def test_both_measured(self):
        ok = lambda: (None, "", "read")  # noqa: E731
        rc, text = self.run_main(check_unreleased=ok, check_lost=ok, sync_issue=lambda *a: "none",
                                 _gh=lambda *a: "262 of 1000\n")
        self.assertEqual(rc, 0)
        self.assertIn("API calls left this hour: 262 of 1000", text)

    def test_an_unreadable_rate_limit_changes_nothing(self):
        def broken(*args):
            raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 502")
        ok = lambda: (None, "", "read")  # noqa: E731
        rc, text = self.run_main(check_unreleased=ok, check_lost=ok, sync_issue=lambda *a: "none",
                                 _gh=broken)
        self.assertEqual(rc, 0)
        self.assertIn("API calls left this hour: unknown", text)

    def test_no_runs_read_is_not_measured(self):
        with mock.patch.multiple(upkeep, _repos=lambda: [], _gh=FakeGh()), \
                self.assertRaises(ValueError):
            upkeep.check_lost()


if __name__ == "__main__":
    unittest.main()
