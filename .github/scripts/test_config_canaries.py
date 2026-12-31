"""Pins the config canaries in lint.yml (workflows#70).

prettier, alex and markdownlint can each pass a job while ignoring a repo
config they cannot load:

- prettier and alex: the reviewdog actions pipe the tool's output through an
  errorformat that drops lines it does not recognise, with no pipefail. A
  prettier config that will not load stops prettier before it checks a file;
  an alex config that will not parse is reported as one dropped line. Either
  way reviewdog sees nothing and the job passes.
- markdownlint: markdownlint-cli skips a project config it cannot parse and
  lints with the default rules, without saying so.

Each job therefore runs a canary step before its reviewdog step: the same tool,
at the same version, loads the repo's config against input from stdin, so no
file is written and no ignore file can hide the input. A canary that cannot run
the tool says so in its own words, so "this check did not run" is never read as
"the config did not load", and neither is ever read as a pass.

These tests run each canary's `run:` script with bash in a temporary directory
that holds only the fixture files. They need node, npm and npx on PATH and
network access to registry.npmjs.org; the pin test also reads api.github.com
and ghcr.io.
"""
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest
import urllib.request

from test_push_reporters import load_jobs, reviewdog_step

CANARIES = {
    "prettier": "prettier config canary",
    "alex": "alex config canary",
    "markdownlint": "markdownlint config canary",
}
PRETTIER_STEPS = ["create package.json", "prettier config canary"]
ALEX_STEPS = ["alex config canary"]
MARKDOWNLINT_STEPS = ["markdownlint config canary"]

DID_NOT_RUN = "this check did not run"
DID_NOT_LOAD = "could not load"

STEP_TIMEOUT = 900  # seconds; a cold npx fetch is the slow part


def step_index(job_name, step_name, jobs=None):
    """Index of the job's step called step_name; AssertionError if absent."""
    jobs = jobs or load_jobs()
    steps = jobs[job_name].get("steps", [])
    hits = [i for i, s in enumerate(steps) if s.get("name") == step_name]
    if not hits:
        raise AssertionError(f"no step named {step_name} in job {job_name}")
    return hits[0]


def canary_run(job_name):
    jobs = load_jobs()
    return jobs[job_name]["steps"][step_index(job_name, CANARIES[job_name], jobs)]["run"]


def _run_steps_in(workdir, job, step_names, tree, path_prefix=None):
    jobs = load_jobs()
    indices = [step_index(job, name, jobs) for name in step_names]
    if indices != sorted(indices) or len(set(indices)) != len(indices):
        raise AssertionError(f"steps {step_names} are not in this order in job {job}")
    for rel, content in tree.items():
        path = pathlib.Path(workdir, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    # The pin test needs GITHUB_TOKEN; the canaries' npm/npx children must not get it.
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    if path_prefix:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    output = []
    with tempfile.TemporaryDirectory() as scripts:
        for n, i in enumerate(indices):
            script = pathlib.Path(scripts, f"step{n}.sh")
            script.write_text(jobs[job]["steps"][i]["run"])
            proc = subprocess.run(
                ["bash", "-e", str(script)], cwd=workdir, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                timeout=STEP_TIMEOUT)
            output.append(proc.stdout)
            if proc.returncode != 0:
                return proc.returncode, "".join(output)
    return 0, "".join(output)


def run_steps(job, step_names, tree, path_prefix=None):
    """Run the named steps' scripts, in order, in a fresh dir holding `tree`.

    Returns (rc of the first failing step or 0, combined stdout+stderr).
    """
    with tempfile.TemporaryDirectory() as workdir:
        return _run_steps_in(workdir, job, step_names, tree, path_prefix)


def listing(workdir):
    """Relative paths under workdir, not descending into node_modules."""
    found = set()
    for root, dirs, files in os.walk(workdir):
        rel_root = os.path.relpath(root, workdir)
        if "node_modules" in dirs:
            found.add(os.path.normpath(os.path.join(rel_root, "node_modules")))
            dirs.remove("node_modules")
        for name in files:
            found.add(os.path.normpath(os.path.join(rel_root, name)))
    return found


class Structure(unittest.TestCase):
    def test_one_canary_per_job_before_its_reviewdog_step(self):
        jobs = load_jobs()
        for job, name in CANARIES.items():
            with self.subTest(job=job):
                steps = jobs[job].get("steps", [])
                found = [i for i, s in enumerate(steps) if s.get("name") == name]
                self.assertEqual(len(found), 1, f"{job}: expected 1 step named {name}, found {len(found)}")
                self.assertLess(found[0], reviewdog_step(jobs[job])[0],
                                f"{job}: the canary must run before the reviewdog step")
                if job == "prettier":
                    self.assertGreater(found[0], step_index("prettier", "create package.json", jobs),
                                       "prettier: the canary needs the package.json step before it")

    def test_canaries_use_no_expressions(self):
        for job in CANARIES:
            with self.subTest(job=job):
                self.assertNotIn("${{", canary_run(job))

    def test_canaries_are_plain_run_steps(self):
        # No env, shell, working-directory or with: the tests run only `run`, and
        # a canary must never get a token (it runs third-party npm code).
        jobs = load_jobs()
        for job, name in CANARIES.items():
            with self.subTest(job=job):
                self.assertEqual(sorted(jobs[job]["steps"][step_index(job, name, jobs)]), ["name", "run"])

    def test_canaries_write_nothing(self):
        cases = {
            "prettier": (PRETTIER_STEPS, ".prettierrc", "{}\n", "{\n",
                         {"package.json", "package-lock.json", "node_modules"}),
            "alex": (ALEX_STEPS, ".alexrc", "{}\n", "{\n", set()),
            "markdownlint": (MARKDOWNLINT_STEPS, ".markdownlint.yml", "MD041: true\n", "MD018: [\n", set()),
        }
        for job, (steps, cfg, good, bad, extras) in cases.items():
            for content, want_rc in ((good, 0), (bad, 1)):
                with self.subTest(job=job, rc=want_rc), tempfile.TemporaryDirectory() as workdir:
                    rc, out = _run_steps_in(workdir, job, steps, {cfg: content})
                    self.assertEqual(rc, want_rc, out)
                    self.assertEqual(listing(workdir), {cfg} | extras)


def stub_dir(testcase, *commands):
    """A PATH dir whose `commands` print a line and exit 1."""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    for command in commands:
        path = pathlib.Path(tmp.name, command)
        path.write_text(f"#!/bin/sh\necho 'stub {command}: refusing' >&2\nexit 1\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return tmp.name


class Credentials(unittest.TestCase):
    def test_canaries_get_no_github_token(self):
        # self-lint gives this suite a token for the pin test; the canaries run npm,
        # npx and third-party package code, which must never see it.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        seen = pathlib.Path(tmp.name, "seen")
        for command in ("npm", "npx"):
            path = pathlib.Path(tmp.name, command)
            path.write_text("#!/bin/sh\necho \"GITHUB_TOKEN=${GITHUB_TOKEN:-unset} GH_TOKEN=${GH_TOKEN:-unset}\""
                            f" >> '{seen}'\nexit 1\n")
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        sentinel = "canary-token-sentinel"
        for var in ("GITHUB_TOKEN", "GH_TOKEN"):
            old = os.environ.get(var)
            os.environ[var] = sentinel
            self.addCleanup(lambda v=var, o=old: os.environ.pop(v) if o is None else os.environ.__setitem__(v, o))
        for job, steps in (("prettier", PRETTIER_STEPS), ("alex", [CANARIES["alex"]]),
                           ("markdownlint", [CANARIES["markdownlint"]])):
            with self.subTest(job=job):
                seen.unlink(missing_ok=True)
                rc, out = run_steps(job, steps, {".markdownlint.yml": "MD013: false\n"}, path_prefix=tmp.name)
                self.assertEqual(rc, 1, out)
                self.assertTrue(seen.exists(), f"the stub was not reached: {out}")
                self.assertNotIn(sentinel, seen.read_text())


class Prettier(unittest.TestCase):
    def run_canary(self, tree, path_prefix=None):
        return run_steps("prettier", PRETTIER_STEPS, tree, path_prefix)

    def test_prettier_passes_with_no_config(self):
        rc, out = self.run_canary({})
        self.assertEqual(rc, 0, out)

    def test_prettier_passes_valid_config_that_reformats(self):
        rc, out = self.run_canary({".prettierrc": '{"tabWidth": 4}\n'})
        self.assertEqual(rc, 0, out)

    def test_prettier_fails_on_unparseable_config(self):
        rc, out = self.run_canary({".prettierrc": "{\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error", out)
        self.assertIn("Invalid configuration", out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_prettier_fails_on_missing_plugin(self):
        rc, out = self.run_canary({".prettierrc": '{"plugins": ["prettier-plugin-nope"]}\n'})
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_prettier_fails_on_override_scoped_to_yml(self):
        cfg = '{"overrides": [{"files": "*.yml", "options": {"parser": "nope"}}]}\n'
        rc, out = self.run_canary({".prettierrc": cfg})
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_prettier_fails_on_override_scoped_to_yaml(self):
        cfg = '{"overrides": [{"files": "*.yaml", "options": {"parser": "nope"}}]}\n'
        rc, out = self.run_canary({".prettierrc": cfg})
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_prettier_fails_when_prettierignore_lists_canary(self):
        rc, out = self.run_canary({".prettierrc": "{\n", ".prettierignore": "lint-config-canary.*\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_prettier_install_failure_is_its_own_error(self):
        rc, out = self.run_canary({}, stub_dir(self, "npm"))
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_RUN, out)
        self.assertNotIn(DID_NOT_LOAD, out)


class Alex(unittest.TestCase):
    def run_canary(self, tree, path_prefix=None):
        return run_steps("alex", ALEX_STEPS, tree, path_prefix)

    def test_alex_passes_with_no_config(self):
        rc, out = self.run_canary({})
        self.assertEqual(rc, 0, out)

    def test_alex_passes_valid_config(self):
        rc, out = self.run_canary({".alexrc": '{"allow": ["him"]}\n'})
        self.assertEqual(rc, 0, out)

    def test_alex_fails_on_unparseable_config(self):
        rc, out = self.run_canary({".alexrc": "{\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error", out)
        self.assertIn("Cannot parse file", out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_alex_fails_when_alexignore_covers_everything(self):
        rc, out = self.run_canary({".alexrc": "{\n", ".alexignore": "*\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_LOAD, out)

    def test_alex_passes_when_alexignore_covers_everything(self):
        rc, out = self.run_canary({".alexrc": "{}\n", ".alexignore": "*\n"})
        self.assertEqual(rc, 0, out)

    def test_alex_unresolved_version_is_its_own_error(self):
        rc, out = self.run_canary({".alexrc": "{}\n"}, stub_dir(self, "npm"))
        self.assertEqual(rc, 1, out)
        self.assertIn("could not resolve alex's version", out)
        self.assertIn(DID_NOT_RUN, out)
        self.assertNotIn(DID_NOT_LOAD, out)

    def test_alex_unfetchable_is_its_own_error(self):
        rc, out = self.run_canary({".alexrc": "{}\n"}, stub_dir(self, "npx"))
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_RUN, out)
        self.assertNotIn(DID_NOT_LOAD, out)


class Markdownlint(unittest.TestCase):
    def run_canary(self, tree, path_prefix=None):
        return run_steps("markdownlint", MARKDOWNLINT_STEPS, tree, path_prefix)

    def test_markdownlint_passes_with_no_config(self):
        rc, out = self.run_canary({})
        self.assertEqual(rc, 0, out)

    def test_markdownlint_fails_on_broken_markdownlintrc_alone(self):
        # markdownlint-cli reads .markdownlintrc (through rc) on every run.
        rc, out = self.run_canary({".markdownlintrc": "{\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=.markdownlintrc::", out)

    def test_markdownlint_fails_on_broken_markdownlintrc_beside_valid_config(self):
        # The crash exits 1, which on empty stdin is never a lint result.
        rc, out = self.run_canary({".markdownlintrc": "{\n", ".markdownlint.yml": "MD013: false\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=.markdownlintrc::", out)

    def test_markdownlint_passes_valid_markdownlintrc(self):
        rc, out = self.run_canary({".markdownlintrc": '{"MD013": false}\n'})
        self.assertEqual(rc, 0, out)
        self.assertIn(".markdownlintrc loads", out)

    def test_markdownlint_passes_valid_config(self):
        rc, out = self.run_canary({".markdownlint.yml": "MD041: true\n"})
        self.assertEqual(rc, 0, out)

    def test_markdownlint_passes_config_with_required_headings(self):
        rc, out = self.run_canary({".markdownlint.yml": 'MD043:\n  headings: ["# Title"]\n'})
        self.assertEqual(rc, 0, out)

    def test_markdownlint_fails_on_unparseable_config(self):
        # Every name markdownlint-cli 0.50.0 reads as a project config.
        for cfg, bad in ((".markdownlint.jsonc", "{\n"), (".markdownlint.json", "{\n"),
                         (".markdownlint.yaml", "MD018: [\n"), (".markdownlint.yml", "MD018: [\n")):
            with self.subTest(cfg=cfg):
                rc, out = self.run_canary({cfg: bad})
                self.assertEqual(rc, 1, out)
                self.assertIn(f"::error file={cfg}::", out)

    def test_markdownlint_fails_on_missing_extends(self):
        rc, out = self.run_canary({".markdownlint.yml": "extends: nope.json\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=.markdownlint.yml::", out)

    def test_markdownlint_fails_with_valid_sibling_config(self):
        # markdownlint lints with the valid sibling, and lint results would
        # overwrite the broken config's exit 4 with 1: only empty input keeps it.
        rc, out = self.run_canary({".markdownlint.json": "{}\n", ".markdownlint.yml": "MD018: [\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=.markdownlint.yml::", out)

    def test_markdownlint_fails_when_markdownlintignore_covers_everything(self):
        rc, out = self.run_canary({".markdownlint.yml": "MD018: [\n", ".markdownlintignore": "*\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=.markdownlint.yml::", out)

    def test_markdownlint_unrunnable_is_its_own_error(self):
        rc, out = self.run_canary({".markdownlint.yml": "MD041: true\n"}, stub_dir(self, "npx"))
        self.assertEqual(rc, 1, out)
        self.assertIn(DID_NOT_RUN, out)
        self.assertNotIn(DID_NOT_LOAD, out)
        self.assertNotIn("loads", out)

    def test_markdownlint_checks_every_present_config(self):
        # The valid .markdownlint.json is checked first; the loop must not stop there.
        rc, out = self.run_canary({".markdownlint.json": "{}\n", ".markdownlint.yml": "MD018: [\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn(".markdownlint.json loads", out)
        self.assertIn("::error file=.markdownlint.yml::", out)


INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MANIFEST_ACCEPT = ",".join(sorted(INDEX_TYPES | {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}))


def http_get(url, accept=None, token=None):
    req = urllib.request.Request(url)
    if accept:
        req.add_header("Accept", accept)
    if token:
        # Not forwarded on redirect: ghcr hands blob reads to a signed URL on
        # another host, which must not receive the registry token.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


class MarkdownlintPin(unittest.TestCase):
    def test_markdownlint_pin_matches_action_image(self):
        run = canary_run("markdownlint")  # first, so a missing canary fails offline

        steps = load_jobs()["markdownlint"]["steps"]
        refs = [s["uses"] for s in steps if s.get("uses", "").startswith("step-security/action-markdownlint@")]
        self.assertEqual(len(refs), 1, f"expected 1 step-security/action-markdownlint step, found {refs}")
        sha = refs[0].split("@", 1)[1]
        self.assertRegex(sha, r"^[0-9a-f]{40}$", "the action must be pinned to a full commit sha")

        import yaml  # imported by test_push_reporters already; local for clarity
        action = yaml.safe_load(http_get(
            f"https://api.github.com/repos/step-security/action-markdownlint/contents/action.yml?ref={sha}",
            accept="application/vnd.github.raw+json", token=os.environ.get("GITHUB_TOKEN")))
        image = action["runs"]["image"]
        m = re.fullmatch(r"docker://ghcr\.io/([^:@]+)(?::[^@]+)?@(sha256:[0-9a-f]{64})", image)
        self.assertIsNotNone(m, f"action.yml at {sha} does not run a ghcr image by digest: {image}")
        name, digest = m.groups()

        token = json.loads(http_get(f"https://ghcr.io/token?scope=repository:{name}:pull"))["token"]
        manifest = json.loads(http_get(f"https://ghcr.io/v2/{name}/manifests/{digest}", MANIFEST_ACCEPT, token))
        if manifest.get("mediaType") in INDEX_TYPES:
            amd64 = [d["digest"] for d in manifest["manifests"]
                     if d.get("platform", {}).get("os") == "linux"
                     and d.get("platform", {}).get("architecture") == "amd64"]
            self.assertEqual(len(amd64), 1, f"expected 1 linux/amd64 manifest in {digest}")
            manifest = json.loads(http_get(f"https://ghcr.io/v2/{name}/manifests/{amd64[0]}", MANIFEST_ACCEPT, token))
        config = json.loads(http_get(f"https://ghcr.io/v2/{name}/blobs/{manifest['config']['digest']}", token=token))

        env = [e for e in config["config"].get("Env", []) if e.startswith("MARKDOWNLINT_CLI_VERSION=")]
        self.assertEqual(len(env), 1, f"image {digest} sets no MARKDOWNLINT_CLI_VERSION")
        version = env[0].split("=", 1)[1].lstrip("v")
        # One version line, used by every npx call: a half-done bump (probe at one
        # version, loop at another) must not be able to pass this test.
        pinned = re.findall(r"^\s*v=(\S+)\s*$", run, re.M)
        self.assertEqual(len(pinned), 1, "the canary must set its markdownlint-cli version once, as v=X.Y.Z")
        self.assertEqual(re.findall(r"markdownlint-cli@[0-9]", run), [],
                         "every npx call must use markdownlint-cli@$v, not a literal version")
        self.assertEqual(pinned[0], version,
                         f"step-security/action-markdownlint@{sha} runs markdownlint-cli {version}. "
                         "The action pin moved; update the canary to the same version.")


if __name__ == "__main__":
    unittest.main()
