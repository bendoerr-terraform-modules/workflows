import os
import pathlib
import subprocess
import tempfile
import unittest

PROBE = pathlib.Path(__file__).with_name("egress_probe.sh")
CURL = """#!/usr/bin/env bash
url="${@: -1}"; echo "$url" >> "$STUB/urls"
case "$url" in *github.com) f=allowed;; *example.com) f=name;; *) f=raw;; esac
rc=$(head -1 "$STUB/$f"); sed -i 1d "$STUB/$f"; exit "$rc"
"""


def run(allowed=(0, 0, 0, 0, 0), name=7, ip=7, route="default via 10.0.0.1 dev eth0"):
    with tempfile.TemporaryDirectory() as d:
        stub = pathlib.Path(d)
        (stub / "allowed").write_text("".join(f"{c}\n" for c in allowed))
        (stub / "name").write_text(f"{name}\n")
        (stub / "route").write_text(route)
        bin_ = stub / "bin"
        bin_.mkdir()
        (bin_ / "curl").write_text(CURL)
        (stub / "raw").write_text(f"{ip}\n")
        (bin_ / "ip").write_text('#!/usr/bin/env bash\ncat "$STUB/route"\n')
        for f in bin_.iterdir():
            f.chmod(0o755)
        r = subprocess.run([str(PROBE)], capture_output=True, text=True, env={
            "PATH": f"{bin_}:{os.environ['PATH']}", "STUB": d, "PROBE_SLEEP": "0"})
        return r.returncode, r.stdout, (stub / "urls").read_text().split()


class EgressProbe(unittest.TestCase):
    def test_blocking_works(self):
        rc, out, urls = run()
        self.assertEqual(rc, 0)
        self.assertEqual(urls, ["https://github.com"] * 5 + ["https://example.com", "https://1.0.0.1"])
        self.assertEqual(out.splitlines()[-1], "iface=eth0")

    def test_raw_ip_reached_is_a_failure(self):      # AWS runners, agents before v0.18.2
        rc, out, _ = run(name=28, ip=0, route="default via 10.0.0.1 dev enp39s0 proto dhcp")
        self.assertEqual(rc, 1)
        self.assertIn("raw IP: REACHED", out)
        self.assertEqual(out.splitlines()[-1], "iface=enp39s0")

    def test_raw_ip_timeout_is_not_measured(self):
        rc, out, _ = run(ip=28)
        self.assertEqual(rc, 2)
        self.assertIn("raw IP: NOT MEASURED (curl 28)", out)

    def test_one_refused_allowed_request_fails(self):  # the westus2 fault
        rc, out, _ = run(allowed=(0, 0, 7, 0, 0))
        self.assertEqual(rc, 1)
        self.assertIn("allowed: 4 of 5", out)

    def test_unlisted_name_reached_is_a_failure(self):
        self.assertEqual(run(name=0)[0], 1)

    def test_unlisted_name_timeout_is_not_measured(self):
        rc, out, _ = run(name=28)
        self.assertEqual(rc, 2)
        self.assertIn("unlisted name: NOT MEASURED (curl 28)", out)

    def test_a_connection_that_failed_later_was_still_a_connection(self):
        for code in (35, 52, 56, 60):  # TLS, empty reply, reset, certificate
            with self.subTest(code=code):
                rc, out, _ = run(name=code)
                self.assertEqual(rc, 1)
                self.assertIn("unlisted name: REACHED", out)
                self.assertEqual(run(ip=code)[0], 1)

    def test_a_failure_wins_over_not_measured(self):
        self.assertEqual(run(name=0, ip=28)[0], 1)

    def test_no_default_route(self):
        rc, out, _ = run(route="")
        self.assertEqual((rc, out.splitlines()[-1]), (0, "iface=unknown"))


if __name__ == "__main__":
    unittest.main()
