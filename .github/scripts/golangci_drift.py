"""Weekly check: is lint.yml's pinned golangci-lint default behind upstream?

The default lives in a `with:`-style workflow_call input, which dependabot's
github-actions ecosystem cannot see, so nothing else notices when upstream
moves. Run by .github/workflows/golangci-drift.yml; unit-tested by
test_golangci_drift.py (run in self-lint).

Exit 0 on any measured outcome (including "behind": the issue IS the signal).
Exit 2 when the pin or upstream cannot be read - never report "current" on a
read that did not happen.
"""

import json
import os
import re
import subprocess
import sys

import yaml

TITLE_PREFIX = "golangci-lint pin drift:"
DRIFT_WORKFLOW = ".github/workflows/golangci-drift.yml"
CONTROL_SUFFIX = "[control run]"
PINNED_INPUTS = ("golangci_lint_version", "tflint_version")

PRECONDITION = (
    "Before bumping past the first version that stops RUNNING `exhaustive.check: map`: "
    "the caller configs must first move `map` -> `mapliteral` in the same per-repo PR as the "
    "pre-commit hook bump (workflows#40). v2.12.2 and v2.14.0 (measured; v2.13.x not tested) "
    "reject `mapliteral` at run time; v2.15.0 accepts both. Test with `golangci-lint run`, not `config verify` - verify is a "
    "schema check and passed while run failed (2026-12-03 bench)."
)

MEASURE = (
    "Measure before bumping: run `golangci-lint run` on the FULL TREE of every caller module "
    "under both versions. `lint.yml` uses reviewdog `filter_mode: file`, so a green CI run "
    "after a bump proves nothing about files the PR did not touch."
)

_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def parse_version(tag: str) -> tuple[int, int, int]:
    m = _VERSION.match(tag)
    if not m:
        raise ValueError(f"not a stable vX.Y.Z version: {tag!r}")
    return int(m[1]), int(m[2]), int(m[3])


def pinned_default(lint_yaml: str) -> str:
    doc = yaml.safe_load(lint_yaml) or {}
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    node = doc.get("on", doc.get(True))
    path = ["on", "workflow_call", "inputs", "golangci_lint_version", "default"]
    for key in path[1:]:
        if not isinstance(node, dict) or key not in node:
            raise KeyError(".".join(path))
        node = node[key]
    if not node:
        raise KeyError(".".join(path) + " is empty")
    return str(node)


def coalesce_problems(lint_yaml: str, inputs: tuple) -> list[str]:
    """Every reference to a pinned input must fall back to that input's own default.

    `${{ inputs.X }}` alone lets a caller's explicit "" unpin the tool (workflows#27),
    and `${{ inputs.X || 'v1' }}` whose literal differs from X's `default:` is a
    half-done bump: the drift job reads `default`, CI runs the fallback.
    """
    doc = yaml.safe_load(lint_yaml) or {}
    declared = (doc.get("on", doc.get(True)) or {}).get("workflow_call", {}).get("inputs", {})
    problems = []
    for name in inputs:
        default = str((declared.get(name) or {}).get("default", ""))
        refs = re.findall(r"\$\{\{\s*inputs\." + re.escape(name) + r"\b(.*?)\}\}", lint_yaml)
        if not refs:
            problems.append(f"{name}: never referenced")
        for tail in refs:
            m = re.fullmatch(r"\s*\|\|\s*'([^']*)'\s*", tail)
            if not m:
                problems.append(f"{name}: reference without a `|| '<default>'` fallback")
            elif m[1] != default:
                problems.append(f"{name}: fallback {m[1]!r} != default {default!r}")
    return problems


def is_behind(pinned: tuple, latest: tuple) -> bool:
    return tuple(latest[:2]) > tuple(pinned[:2])


def issue_title(pinned: str, latest: str, forced: bool = False) -> str:
    title = f"{TITLE_PREFIX} {pinned} → {latest}"
    return f"{title} {CONTROL_SUFFIX}" if forced else title


def issue_body(pinned: str, latest: str) -> str:
    return "\n\n".join([
        f"`lint.yml`'s `golangci_lint_version` default is **{pinned}**; "
        f"upstream `golangci/golangci-lint` latest is **{latest}**.",
        MEASURE,
        PRECONDITION,
        f"Opened by `{DRIFT_WORKFLOW}`. It edits this issue while the pin is behind "
        "and closes it once the pin catches up.",
    ])


def select_ours(issues: list[dict], forced: bool) -> list[int]:
    """Open drift issues this run may act on.

    A forced (control) run only touches `[control run]` issues, so testing the
    machinery can never close or rename a real drift issue. An unforced run owns
    every drift issue, which also lets the real cron clean up a leftover control.
    """
    ours = [i for i in issues if i["title"].startswith(TITLE_PREFIX)]
    if forced:
        ours = [i for i in ours if i["title"].endswith(CONTROL_SUFFIX)]
    return sorted(i["number"] for i in ours)


def survivor_and_extras(issues: list[dict]) -> tuple[int | None, list[int]]:
    """Pick the one drift issue to keep; the rest are duplicates to close.

    Prefer a real issue over a `[control run]` one, so a leftover control issue
    is never renamed into the real one while the real one stays open beside it.
    """
    if not issues:
        return None, []
    real = [i["number"] for i in issues if not i["title"].endswith(CONTROL_SUFFIX)]
    keep = min(real) if real else min(i["number"] for i in issues)
    return keep, sorted(i["number"] for i in issues if i["number"] != keep)


def plan_action(behind: bool, open_issue_numbers: list[int]) -> tuple[str, int | None]:
    if behind:
        return ("edit", min(open_issue_numbers)) if open_issue_numbers else ("create", None)
    return ("close", min(open_issue_numbers)) if open_issue_numbers else ("none", None)


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv
    try:
        forced_pin = os.environ.get("FORCE_PINNED", "")
        if forced_pin:
            pinned = forced_pin
        else:
            with open(os.environ.get("LINT_YML", ".github/workflows/lint.yml")) as fh:
                pinned = pinned_default(fh.read())
        latest = _gh("api", "repos/golangci/golangci-lint/releases/latest", "--jq", ".tag_name").strip()
        behind = is_behind(parse_version(pinned), parse_version(latest))

        if dry_run:
            action, number = ("create" if behind else "none"), None
        else:
            listed = json.loads(_gh("issue", "list", "--state", "open", "--limit", "1000",
                                    "--json", "number,title"))
            ours = select_ours(listed, bool(forced_pin))
            keep, extras = survivor_and_extras([i for i in listed if i["number"] in ours])
            for dup in extras:
                _gh("issue", "close", str(dup), "--comment",
                    f"Duplicate of #{keep}; closed by {DRIFT_WORKFLOW}.")
            if extras:
                print(f"closed_duplicates={extras} kept={keep}", file=sys.stderr)
            action, number = plan_action(behind, [keep] if keep else [])
            title = issue_title(pinned, latest, bool(forced_pin))
            if action == "create":
                url = _gh("issue", "create", "--title", title, "--body", issue_body(pinned, latest)).strip()
                number = int(url.rstrip("/").rsplit("/", 1)[-1])
            elif action == "edit":
                _gh("issue", "edit", str(number), "--title", title, "--body", issue_body(pinned, latest))
            elif action == "close":
                _gh("issue", "close", str(number), "--comment",
                    f"Pin {pinned} is current with upstream {latest}; closed by {DRIFT_WORKFLOW}.")

        print(f"pinned={pinned} latest={latest} action={action} issue={number if number else '-'} "
              f"forced={'yes' if forced_pin else 'no'} dry_run={'yes' if dry_run else 'no'}")
        return 0
    except Exception as exc:  # noqa: BLE001 - every failure is a loud exit 2, by contract
        detail = getattr(exc, "stderr", "") or ""
        print(f"golangci-drift: NOT MEASURED - {exc} {detail}".strip(), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
