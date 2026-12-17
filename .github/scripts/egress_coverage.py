#!/usr/bin/env python3
"""Say which kinds of runner the egress self-test landed on.

GitHub picks the cloud, not us. Azure runners use eth0 and AWS runners don't, so a
green run with eth0 only says nothing about AWS. This reports; the probe jobs gate.
"""

import json
import os

JOBS = 12


def summary(outputs: dict[str, str]) -> tuple[str, bool]:
    """The summary line, and whether a runner with a known, non-eth0 interface was seen."""
    ifaces = [name for name in outputs.values() if name]
    eth0 = ifaces.count("eth0")
    unknown = ifaces.count("unknown")
    other = len(ifaces) - eth0 - unknown
    line = (f"{len(ifaces)} of {JOBS} jobs reported. "
            f"eth0: {eth0}, other: {other}, unknown: {unknown}.")
    return line, other > 0


def main() -> None:
    line, aws_sampled = summary(json.loads(os.environ["IFACES"]))
    print(line)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
        fh.write(line + "\n")
        if not aws_sampled:
            fh.write("\nAWS-hosted runners were not sampled in this run.\n")
    if not aws_sampled:
        print("::warning::AWS-hosted runners were not sampled in this run")


if __name__ == "__main__":
    main()
