import io
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from egress_coverage import main, summary


class Summary(unittest.TestCase):
    def test_mixed(self):
        self.assertEqual(
            summary({"iface_1": "eth0", "iface_2": "enp39s0", "iface_3": "eth0"}),
            ("3 of 12 jobs reported. eth0: 2, other: 1, unknown: 0.", True))

    def test_all_azure_is_not_aws(self):
        self.assertFalse(summary({f"iface_{n}": "eth0" for n in range(1, 13)})[1])

    def test_unknown_is_not_aws(self):
        self.assertEqual(
            summary({"iface_1": "unknown", "iface_2": ""}),
            ("1 of 12 jobs reported. eth0: 0, other: 0, unknown: 1.", False))

    def test_nothing_reported(self):
        self.assertEqual(
            summary({}), ("0 of 12 jobs reported. eth0: 0, other: 0, unknown: 0.", False))


class Main(unittest.TestCase):
    def run_main(self, outputs):
        with tempfile.TemporaryDirectory() as d:
            step = pathlib.Path(d) / "summary.md"
            out = io.StringIO()
            env = {"IFACES": json.dumps(outputs), "GITHUB_STEP_SUMMARY": str(step)}
            with mock.patch.dict(os.environ, env), redirect_stdout(out):
                main()
            return out.getvalue(), step.read_text()

    def test_warns_when_aws_was_not_sampled(self):
        out, step = self.run_main({"iface_1": "eth0"})
        self.assertIn("::warning::AWS-hosted runners were not sampled in this run", out)
        self.assertIn("eth0: 1", step)

    def test_no_warning_when_aws_was_sampled(self):
        out, _ = self.run_main({"iface_1": "enp39s0"})
        self.assertNotIn("::warning::", out)


if __name__ == "__main__":
    unittest.main()
