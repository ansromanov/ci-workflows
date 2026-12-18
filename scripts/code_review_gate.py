#!/usr/bin/env python3
"""The `code-review` merge gate: green only when the pull request's current head commit was reviewed.

The author reviews a pull request (`/code-review`), fixes the findings, then comments
`<!-- code-review: done --> head <full SHA>: ...`. The gate passes when such a comment, written by a
trusted author, names the current head SHA. A new push moves the head, so the old marker no longer
counts and the gate fails again. One exception: a marker for an older commit M still counts when M is
an ancestor of the head and the pull request's own diff (merge-base with the base branch to the
commit) is unchanged, so merging the base branch into the pull request keeps the gate green. Dependabot and release pull requests pass automatically.

Two events run it (see code-review/action.yml):
- `pull_request`: evaluate the pull request; exit 1 when it is not reviewed (the check goes red).
- `issue_comment`: a marker comment arrived. A comment cannot change the check of the pull request's
  commit, so re-run the latest `pull_request` run of this workflow for that head; it then sees the
  comment. Anything else is ignored.

Optional pin-only rule: when PIN_LINE_PATTERN and PIN_FILE_PATTERN are both set, a pull request passes
without a marker if it only modifies files matching PIN_FILE_PATTERN and every added or removed line
matches PIN_LINE_PATTERN (a dependency pin). Anything else in the diff leaves the marker rule in force.

Environment: GH_TOKEN, REPO (owner/name), EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_WORKFLOW_REF,
TRUSTED_ASSOCIATIONS (comma list, default OWNER,MEMBER,COLLABORATOR), PIN_LINE_PATTERN, PIN_FILE_PATTERN.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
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


class GitError(Exception):
    """The history needed to compare two commits is not available."""


class GitRepo:
    """Read-only questions about a local clone; `base` is the ref of the pull request's base branch."""

    def __init__(self, path: str, base: str) -> None:
        self.path, self.base = path, base

    def _git(self, *args: str, ok: Tuple[int, ...] = (0,), stdin: Optional[str] = None) -> Tuple[int, str]:
        done = subprocess.run(
            ["git", *args], cwd=self.path, input=stdin, capture_output=True, text=True, check=False
        )
        if done.returncode not in ok:
            raise GitError(f"git {args[0]} failed ({done.returncode}): {done.stderr.strip()[:200]}")
        return done.returncode, done.stdout

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return self._git("merge-base", "--is-ancestor", ancestor, descendant, ok=(0, 1))[0] == 0

    def change_id(self, commit: str) -> str:
        """Stable patch id of the pull request's own change as of `commit` ("" for an empty change)."""
        fork = self._git("merge-base", self.base, commit)[1].strip()
        diff = self._git("diff", "--no-ext-diff", fork, commit)[1]
        return self._git("patch-id", "--stable", stdin=diff)[1].split(" ")[0].strip()


def fetch_history(repo: str, token: str, base: str, head: str, shas: List[str]) -> GitRepo:
    """Clone of commits and trees (blobs on demand) of the base branch and the given commits."""
    path = tempfile.mkdtemp(prefix="code-review-")
    git = GitRepo(path, "refs/remotes/origin/base")
    git._git("init", "-q")
    git._git("remote", "add", "origin", f"https://github.com/{repo}.git")
    git._git("config", "extensions.partialClone", "origin")
    # The token travels in a header, never in the URL. It sits in this throwaway clone's config so that
    # the lazy blob fetches done by `git diff` authenticate too (private repositories).
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    print(f"::add-mask::{auth}")
    git._git("config", "http.https://github.com/.extraheader", f"AUTHORIZATION: basic {auth}")
    fetch = ["fetch", "-q", "--no-tags", "--filter=blob:none", "origin"]
    git._git(*fetch, f"+refs/heads/{base}:refs/remotes/origin/base", head)
    for sha in shas:  # a marked commit may be gone after a force push; that one just cannot count
        try:
            git._git(*fetch, sha)
        except GitError as error:
            print(f"::warning::cannot fetch {sha[:12]}: {error}")
    return git


def marked_shas(comments: List[Item], trusted: Tuple[str, ...] = DEFAULT_TRUSTED) -> List[str]:
    """Full SHAs named by trusted comments that open with the marker, newest comment first."""
    found: List[str] = []
    for comment in reversed(comments):
        body = comment.get("body") or ""
        if comment.get("author_association") not in trusted or not body.lstrip().startswith(MARKER):
            continue
        for sha in re.findall(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", body.lower()):
            if sha not in found:
                found.append(sha)
    return found


def unchanged_since(git: Any, reviewed: str, head: str) -> bool:
    """True when `reviewed` is an ancestor of `head` and the pull request's own diff is the same."""
    if not git.is_ancestor(reviewed, head):
        return False
    before = git.change_id(reviewed)
    return before is not None and before == git.change_id(head)


def pin_only(files: List[Item], line_pattern: str, file_pattern: str) -> bool:
    """True when every changed line of the diff is a dependency pin: fail closed on anything else.

    Each file must be a modified one whose name matches `file_pattern` and whose patch is present; each
    added or removed line must match `line_pattern` (re.search, so anchor it). An empty pattern, a bad
    pattern, an empty diff, an added, removed or renamed file, or a missing patch (too large, binary)
    all give False.
    """
    if not (line_pattern and file_pattern and files):
        return False
    try:
        line_re, file_re = re.compile(line_pattern), re.compile(file_pattern)
    except re.error:
        return False
    added = removed = 0
    for item in files:
        patch = item.get("patch")
        if item.get("status") != "modified" or not patch or not file_re.search(item.get("filename") or ""):
            return False
        for line in patch.split("\n"):
            if line[:1] not in ("+", "-"):
                continue  # hunk header, context, "\ No newline at end of file"
            if not line_re.search(line[1:]):
                return False
            added, removed = added + (line[0] == "+"), removed + (line[0] == "-")
    return added > 0 and added == removed  # a version bump swaps lines; a pure add or delete is a structural edit


def decide(
    pr: Item,
    comments: List[Item],
    trusted: Tuple[str, ...] = DEFAULT_TRUSTED,
    git: Any = None,
    files: Optional[List[Item]] = None,
    pin: Optional[Tuple[str, str]] = None,
) -> Tuple[bool, str]:
    """(passes or not, reason) for one pull request and its issue comments.

    `git` (optional) lets a marker for an older commit count when only the base branch was merged in.
    `files` (the pull request's files) and `pin` (line pattern, file pattern) let a pull request that
    changes nothing but dependency pins pass without a marker, when a trusted author opened it.
    """
    exempt = exempt_reason(pr)
    if exempt:
        return True, exempt
    sha = (pr.get("head") or {}).get("sha") or ""
    for comment in comments:
        if comment.get("author_association") in trusted and names_head(comment.get("body") or "", sha):
            return True, f"a review marker names the current head {sha[:12]}"
    complete = files is not None and pr.get("changed_files") in (None, len(files))  # the API serves 3000 files at most
    if pin and complete and pr.get("author_association") in trusted and pin_only(files, pin[0], pin[1]):
        return True, "every changed line is a dependency pin (pin-only pull request)"
    if git is not None:
        for old in marked_shas(comments, trusted):
            if old == sha:
                continue
            try:
                if unchanged_since(git, old, sha):
                    return True, f"a review marker names {old[:12]}, an ancestor with the same change as the head {sha[:12]}"
            except GitError as error:
                print(f"::warning::cannot compare {old[:12]} with {sha[:12]}: {error}")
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
    pin = (os.environ.get("PIN_LINE_PATTERN", ""), os.environ.get("PIN_FILE_PATTERN", ""))
    pin = pin if all(pin) else None
    ok, reason = decide(pr, comments, trusted)
    if not ok and pin:
        try:
            files = fetch_all(f"https://api.github.com/repos/{repo}/pulls/{pr.get('number')}/files", token)
        except (OSError, ValueError) as error:
            print(f"::warning::cannot read the pull request files for the pin-only rule: {error}")
        else:
            ok, reason = decide(pr, comments, trusted, files=files, pin=pin)
    candidates = [s for s in marked_shas(comments, trusted) if s != (pr.get("head") or {}).get("sha")]
    if not ok and candidates:
        base = (pr.get("base") or {}).get("ref") or "main"
        head = (pr.get("head") or {}).get("sha") or ""
        try:
            git = fetch_history(repo, token, base, head, candidates[:5])
        except (GitError, OSError) as error:
            print(f"::warning::cannot fetch history to compare older markers: {error}")
        else:
            ok, reason = decide(pr, comments, trusted, git)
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
