#!/usr/bin/env python3
"""Weekly: two things that go wrong here without turning anything red.

1. Unreleased changes. Callers pin a release of this repo, so a merged fix reaches
   nobody until the next tag. A Harden Runner fix once waited here for weeks.
2. Lost egress blocks. When one allowed host doesn't resolve, the Harden Runner agent
   drops its whole block and the job stays green (step-security/harden-runner#722).
   Its log says "Reverted changes". This reads the newest runs of every org repo.

Each keeps at most one issue open here, and closes it when it's over. Run by
.github/workflows/upkeep.yml; tested by test_upkeep.py (run in self-lint).

Exit 0 when both were measured, whatever they found: the issue is the signal. Exit 2
when one wasn't, and then its issue is left alone.
"""

import io
import json
import re
import subprocess
import sys
import zipfile
from collections.abc import Callable

import yaml

ORG = "bendoerr-terraform-modules"
HERE = f"{ORG}/workflows"
WORKFLOW = ".github/workflows/upkeep.yml"
UNRELEASED = "Unreleased changes:"
LOST = "Egress block lost:"
# Every event that starts a workflow in this org's repos.
EVENTS = ("branch_protection_rule", "pull_request", "pull_request_target", "push", "schedule",
          "workflow_dispatch")

_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
# The agent's own log line. A script that only mentions the words has no "GMT:" before them.
_REVERTED = re.compile(r"GMT:Reverted changes\s*$", re.M)


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def _gh_bytes(*args: str) -> bytes:
    return subprocess.run(["gh", *args], check=True, capture_output=True).stdout


def latest_tag(tags: list[str]) -> str:
    versions = [(tuple(map(int, m.groups())), t) for t in tags if (m := _TAG.fullmatch(t))]
    if not versions:
        raise ValueError("no vX.Y.Z tag")
    return max(versions)[1]


def _is_reusable(text: str) -> bool:
    doc = yaml.safe_load(text)
    on = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` as True
    return "workflow_call" in (on or {})


def releasable(changed: list[str], read: Callable[[str], str]) -> list[str]:
    """The changed files that callers get: actions and reusable workflows."""
    kept = []
    for path in changed:
        name = path.rsplit("/", 1)[-1]
        if path.startswith(".github/actions/"):
            if not name.startswith("test_"):
                kept.append(path)
        elif path.startswith(".github/workflows/"):
            try:
                if _is_reusable(read(path)):
                    kept.append(path)
            except FileNotFoundError:  # deleted since the tag: callers may still use it
                kept.append(path)
    return sorted(kept)


def newest_runs(runs: list[dict]) -> list[dict]:
    """The newest finished run per workflow AND event: PR-only jobs never run on main."""
    newest: dict[tuple, dict] = {}
    for run in runs:
        key = (run["workflow_id"], run["event"])
        if run["status"] == "completed" and (
                key not in newest or run["created_at"] > newest[key]["created_at"]):
            newest[key] = run
    return list(newest.values())


def lost_block(blob: bytes) -> bool:
    """Did the agent drop its block in any job of this run (a zip of its logs)?"""
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            texts = [z.read(n).decode("utf-8", "replace") for n in z.namelist()]
    except zipfile.BadZipFile as exc:
        raise ValueError("the log isn't a zip") from exc
    if not any(texts):
        raise ValueError("the log is empty")
    return any(_REVERTED.search(t) for t in texts)


def _open_issues(prefix: str) -> list[dict]:
    """This job's open issues with this prefix, oldest first."""
    listed = json.loads(_gh("issue", "list", "--state", "open", "--limit", "1000",
                            "--json", "number,title,body"))
    return sorted((i for i in listed if i["title"].startswith(prefix)), key=lambda i: i["number"])


def sync_issue(prefix: str, title: str | None, body: str) -> str:
    """Keep exactly one open issue with this prefix, or none when title is None."""
    ours = [i["number"] for i in _open_issues(prefix)]
    for dup in ours[1:]:
        _gh("issue", "close", str(dup), "--comment", f"Duplicate of #{ours[0]}; closed by {WORKFLOW}.")
    if title and ours:
        _gh("issue", "edit", str(ours[0]), "--title", title, "--body", body)
        return f"edited #{ours[0]}"
    if title:
        return "created " + _gh("issue", "create", "--title", title, "--body", body).strip()
    if ours:
        _gh("issue", "close", str(ours[0]), "--comment", f"No longer the case; closed by {WORKFLOW}.")
        return f"closed #{ours[0]}"
    return "none open"


def _read_here(path: str) -> str:
    with open(path) as fh:
        return fh.read()


def check_unreleased() -> tuple[str | None, str, str]:
    tags = _gh("api", "--paginate", f"repos/{HERE}/tags", "--jq", ".[].name").split()
    tag = latest_tag(tags)
    diff = json.loads(_gh("api", f"repos/{HERE}/compare/{tag}...main"))
    if len(diff["files"]) >= 300:  # the API stops there without saying so
        raise ValueError(f"{tag}...main has too many files to list")
    files = releasable([f["filename"] for f in diff["files"]], _read_here)
    read = f"{len(diff['commits'])} commits since {tag}"
    if not files:
        return None, "", read
    commits = [f"- {c['sha'][:7]} {c['commit']['message'].splitlines()[0]}" for c in diff["commits"]]
    body = "\n".join([
        f"These files changed on `main` after **{tag}**. Callers don't have the changes until the "
        "next release:", "", *[f"- `{f}`" for f in files], "", "Commits since the tag:", "",
        *commits, "", f"Kept up to date by `{WORKFLOW}`, which closes it after the release."])
    return f"{UNRELEASED} {len(files)} file(s) since {tag}", body, read


def _repos() -> list[str]:
    return _gh("api", "--paginate", f"orgs/{ORG}/repos?per_page=100",
               "--jq", ".[]|select(.archived|not)|.name").split()


def _files_on_main(repo: str) -> set[str]:
    try:
        return set(_gh("api", f"repos/{ORG}/{repo}/contents/.github/workflows",
                       "--jq", ".[].path").split())
    except subprocess.CalledProcessError as exc:
        if "HTTP 404" in exc.stderr:  # the repo has no workflows
            return set()
        raise


def _recent_runs(url: str) -> list[dict]:
    """The latest runs, and when that list is cut off, the latest ones of every event too.

    Otherwise a busy schedule pushes the last pull request run off the page.
    """
    page = json.loads(_gh("api", url))
    runs = {run["id"]: run for run in page["workflow_runs"]}
    if page["total_count"] > len(runs):
        for event in EVENTS:
            for run in json.loads(_gh("api", f"{url}&event={event}"))["workflow_runs"]:
                runs[run["id"]] = run
    return list(runs.values())


def _started(base: str, run_id: int) -> bool:
    """Did any job of this run start? Not after a broken workflow file or an early cancel."""
    return int(_gh("api", f"{base}/runs/{run_id}/jobs?per_page=100",
                   "--jq", "[.jobs[]|select(.steps|length>0)]|length")) > 0


def check_lost() -> tuple[str | None, str, str]:
    reported = "".join(i["body"] for i in _open_issues(LOST))
    lost, read, expired = [], 0, []
    repos = _repos()
    for repo in repos:
        base = f"repos/{ORG}/{repo}/actions"
        # GitHub keeps listing deleted workflows. Nobody can fix those, so they are skipped.
        on_main = _files_on_main(repo)
        workflows = [w for w in json.loads(_gh("api", f"{base}/workflows?per_page=100",
                                               "--jq", ".workflows")) if w["path"] in on_main]
        for wf in workflows:
            rows = _recent_runs(f"{base}/workflows/{wf['id']}/runs?per_page=100")
            queue = newest_runs(rows)
            while queue:
                run = queue.pop()
                line = f"- {repo}: {run['html_url']} ({run['event']}, {run['created_at']})"
                try:
                    dropped = lost_block(_gh_bytes("api", f"{base}/runs/{run['id']}/logs"))
                except (subprocess.CalledProcessError, ValueError) as exc:
                    error = getattr(exc, "stderr", b"")
                    if b"HTTP 410" in error:
                        expired.append(f"{repo}/{wf['name']} ({run['event']})")
                        # Not a clean log: a run already reported stays until a newer one is clean.
                        if f"{run['html_url']} " in reported:
                            lost.append(line)
                        continue
                    # A run in which no job started has no log (404), or an empty one.
                    if (b"HTTP 404" in error or isinstance(exc, ValueError)) and not _started(
                            base, run["id"]):
                        rows.remove(run)  # look at the run before it
                        queue += [r for r in newest_runs(rows) if r["event"] == run["event"]]
                        continue
                    if isinstance(exc, ValueError):
                        raise ValueError(f"{run['html_url']}: {exc}") from exc
                    raise
                if run.get("conclusion") == "cancelled" and not dropped:
                    rows.remove(run)  # cut short, so not a clean one: look at the run before it
                    queue += [r for r in newest_runs(rows) if r["event"] == run["event"]]
                    continue
                read += 1
                if dropped:
                    lost.append(line)
    if not read:
        raise ValueError("no run was read")
    summary = f"{read} runs in {len(repos)} repos, {len(expired)} with expired logs"
    if expired:
        summary += ": " + ", ".join(expired)
    if not lost:
        return None, "", summary
    body = "\n".join([
        "Harden Runner dropped its egress block in these runs, and the jobs went on without it:", "",
        *lost, "", "Look for `Error resolving allowed domain` in the job's log. If that host is gone "
        "for good, remove it from `allowed-endpoints`. If it was a DNS failure, re-run the job "
        "(step-security/harden-runner#722).", "",
        f"Kept up to date by `{WORKFLOW}`, which reads the newest run per workflow and event: "
        f"{summary}."])
    return f"{LOST} {len(lost)} run(s)", body, summary


def main(argv: list[str] | None = None) -> int:
    dry_run = "--dry-run" in (sys.argv[1:] if argv is None else argv)
    rc = 0
    for prefix, check in ((UNRELEASED, check_unreleased), (LOST, check_lost)):
        try:
            title, body, read = check()
            done = "dry run" if dry_run else sync_issue(prefix, title, body)
            print(f"{title or prefix + ' none'} [{read}] -> {done}")
            if dry_run and title:
                print(body)
        except Exception as exc:  # noqa: BLE001 - any failure is a loud exit 2
            detail = getattr(exc, "stderr", "") or ""
            print(f"{prefix} NOT MEASURED - {exc} {detail}", file=sys.stderr)
            rc = 2
    try:  # reading this is free; one pass takes about 740 calls
        left = _gh("api", "rate_limit", "--jq",
                   '.resources.core|"\\(.remaining) of \\(.limit)"').strip()
    except subprocess.CalledProcessError:
        left = "unknown"
    print(f"API calls left this hour: {left}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
