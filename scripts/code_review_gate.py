#!/usr/bin/env python3
"""The `code-review` merge gate: green only when the pull request's current head commit was reviewed.

The author reviews a pull request (`/code-review`), fixes the findings, then comments
`<!-- code-review: done --> head <full SHA>: ...`. The gate passes when such a comment, written by a
trusted author, names the current head SHA. A new push moves the head, so the old marker no longer
counts and the gate fails again. Dependabot and release pull requests pass automatically.

Two events run it (see code-review/action.yml):
- `pull_request`: evaluate the pull request; exit 1 when it is not reviewed (the check goes red).
- `issue_comment`: a marker comment arrived. A comment cannot change the check of the pull request's
  commit, so re-run the latest `pull_request` run of this workflow for that head; it then sees the
  comment. Anything else is ignored.

Environment: GH_TOKEN, REPO (owner/name), EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_WORKFLOW_REF,
TRUSTED_ASSOCIATIONS (comma list, default OWNER,MEMBER,COLLABORATOR).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from arm_reviewed import EXEMPT_AUTHORS, MARKER, RELEASE_PR, fetch_all, names_head  # noqa: E402

Item = Dict[str, Any]
DEFAULT_TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
RELEASE_BRANCH = "release/next"
WAIT_SECONDS = 300


def exempt_reason(pr: Item) -> Optional[str]:
    """Why the pull request needs no review comment, or None."""
    if (pr.get("user") or {}).get("login") in EXEMPT_AUTHORS:
        return "a Dependabot pull request passes automatically"
    if RELEASE_PR.match((pr.get("title") or "").lstrip()) or (pr.get("head") or {}).get("ref") == RELEASE_BRANCH:
        return "a release pull request passes automatically"
    return None


def decide(pr: Item, comments: List[Item], trusted: Tuple[str, ...] = DEFAULT_TRUSTED) -> Tuple[bool, str]:
    """(passes or not, reason) for one pull request and its issue comments."""
    exempt = exempt_reason(pr)
    if exempt:
        return True, exempt
    sha = (pr.get("head") or {}).get("sha") or ""
    for comment in comments:
        if comment.get("author_association") in trusted and names_head(comment.get("body") or "", sha):
            return True, f"a review marker names the current head {sha[:12]}"
    return False, (
        f"no `{MARKER}` comment names the current head {sha[:12]}: review it (/code-review), "
        "fix the findings, then comment the marker with the full head SHA"
    )


def rerun_target(event: Item, trusted: Tuple[str, ...] = DEFAULT_TRUSTED) -> Optional[int]:
    """The pull request number when this comment is a trusted review marker on a pull request."""
    issue, comment = event.get("issue") or {}, event.get("comment") or {}
    if not issue.get("pull_request"):
        return None
    if "code-review: done" not in (comment.get("body") or ""):
        return None
    if comment.get("author_association") not in trusted:
        return None
    return issue.get("number")


def workflow_file(workflow_ref: str) -> Optional[str]:
    """`owner/repo/.github/workflows/NAME.yml@ref` -> `NAME.yml`."""
    match = re.search(r"/\.github/workflows/([^/@]+)@", workflow_ref or "")
    return match.group(1) if match else None


def pick_run(runs: List[Item]) -> Optional[Item]:
    return max(runs, key=lambda run: run.get("created_at") or "") if runs else None


def api(method: str, path: str, token: str, body: Optional[Item] = None) -> Any:
    request = urllib.request.Request(
        f"https://api.github.com/{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def evaluate(event: Item, repo: str, token: str, trusted: Tuple[str, ...]) -> int:
    pr = event.get("pull_request") or {}
    if exempt_reason(pr):
        print(exempt_reason(pr))
        return 0
    comments = fetch_all(f"https://api.github.com/repos/{repo}/issues/{pr.get('number')}/comments", token)
    ok, reason = decide(pr, comments, trusted)
    print(reason)
    if not ok:
        print(f"::error title=code-review::{reason}")
    return 0 if ok else 1


def rerun(event: Item, repo: str, token: str, trusted: Tuple[str, ...], workflow_ref: str) -> int:
    number = rerun_target(event, trusted)
    if number is None:
        print("not a review marker on a pull request; nothing to do")
        return 0
    name = workflow_file(workflow_ref)
    if not name:
        print(f"::error::cannot tell the workflow file from {workflow_ref!r}")
        return 1
    sha = api("GET", f"repos/{repo}/pulls/{number}", token)["head"]["sha"]
    deadline = time.time() + WAIT_SECONDS
    while True:
        runs = api("GET", f"repos/{repo}/actions/workflows/{name}/runs?event=pull_request&head_sha={sha}", token)
        run = pick_run((runs or {}).get("workflow_runs") or [])
        if run is None:
            print(f"::warning::no pull_request run of {name} for {sha[:12]}; push to start one")
            return 0
        if run.get("status") == "completed":
            break
        if time.time() > deadline:
            print(f"::error::run {run['id']} did not finish in {WAIT_SECONDS}s")
            return 1
        time.sleep(5)
    if run.get("conclusion") == "success":
        print(f"run {run['id']} already passed for {sha[:12]}")
        return 0
    print(f"re-running run {run['id']} for {sha[:12]}")
    api("POST", f"repos/{repo}/actions/runs/{run['id']}/rerun", token)
    return 0


def main() -> int:
    repo, token = os.environ.get("REPO", ""), os.environ.get("GH_TOKEN", "")
    if not (repo and token):
        print(__doc__, file=sys.stderr)
        return 2
    trusted = tuple(
        a.strip() for a in (os.environ.get("TRUSTED_ASSOCIATIONS") or ",".join(DEFAULT_TRUSTED)).split(",") if a.strip()
    )
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        event = json.load(handle)
    name = os.environ.get("EVENT_NAME", "")
    if name in ("pull_request", "pull_request_target"):
        return evaluate(event, repo, token, trusted)
    if name == "issue_comment":
        return rerun(event, repo, token, trusted, os.environ.get("GITHUB_WORKFLOW_REF", ""))
    print(f"event {name!r} is not handled")
    return 0


if __name__ == "__main__":
    sys.exit(main())
