#!/usr/bin/env python3
"""Fail closed: every job the `CI passed` aggregator needs must have succeeded.

A job may also be `skipped` when it is listed for the event: ALLOW_SKIPPED applies to
every event except a pull request, ALLOW_SKIPPED_PR to a pull request only (jobs a
path filter may skip there, e.g. an image build). Anything else - failure, cancelled,
skipped, an empty or unknown result - fails.

Environment: NEEDS (the `toJSON(needs)` of the workflow), ALLOW_SKIPPED and
ALLOW_SKIPPED_PR (comma lists), EVENT_NAME.
"""
import json
import os
import sys

PULL_REQUEST_EVENTS = ("pull_request", "pull_request_target")


def bad_jobs(needs, allow_skipped=(), allow_skipped_pr=(), event=""):
    allowed = set(allow_skipped_pr if event in PULL_REQUEST_EVENTS else allow_skipped)
    if not needs:
        return ["(no needed jobs)"]
    bad = []
    for name, job in needs.items():
        result = job.get("result")
        if result == "success" or (result == "skipped" and name in allowed):
            continue
        bad.append(name)
    return bad


def names(var):
    return {n.strip() for n in os.environ.get(var, "").split(",") if n.strip()}


def main():
    try:
        needs = json.loads(os.environ["NEEDS"])
        if not isinstance(needs, dict):
            raise ValueError("not a JSON object")
    except (KeyError, ValueError) as e:
        print(f"NEEDS must hold the JSON of the needs context: {e!r}", file=sys.stderr)
        return 1
    for name, job in needs.items():
        print(f"{name}: {job.get('result')!r}")
    bad = bad_jobs(needs, names("ALLOW_SKIPPED"), names("ALLOW_SKIPPED_PR"), os.environ.get("EVENT_NAME", ""))
    if bad:
        print("not successful: " + ", ".join(bad), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
