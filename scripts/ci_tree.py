#!/usr/bin/env python3
"""The `ci/tree` commit status: proof that a git tree already passed CI, so it is not tested again.

`write` (last job of a pull request run): record on the pull request's head commit the tree that was
tested (of the merge commit CI checked out) and the configured jobs that succeeded on it.
`read` (push to the default branch): report the jobs that may be skipped because the pushed tree is
exactly the recorded one, the status was written by an allowed author and the run it links to is a
successful pull_request run of this same workflow on the pull request head.

Fail closed: any doubt (no status, another tree, author or run, a fork, an API error, a change to CI,
toolchain or lock files) reports nothing, which means a full run. Neither mode fails the job.

The config (checks, authors, wait_seconds, protected) is a JSON file read from the base branch through
the API, never from the checkout, so a change cannot widen its own rules.

Environment: MODE (read|write), GH_TOKEN, REPO, EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_SHA, CONFIG,
NEEDS (write), RUN_URL (write), GITHUB_API_URL, GITHUB_OUTPUT, GITHUB_SERVER_URL and
GITHUB_WORKFLOW_REF (read).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import time
import urllib.request
from typing import Any, Callable, Dict, List, Tuple

CONTEXT = "ci/tree"
DEFAULT_WAIT_SECONDS = 15
POLL_SECONDS = 3
MAX_DESCRIPTION = 140
MAX_FILES = 300  # the commit API lists this many at most per page: more means an incomplete list
DESCRIPTION = re.compile(r"tree=([0-9a-f]{40}) checks=([^\s]+)")

# Never skipped, whatever the config says (it can only add patterns). The reason is the build cache, not
# the result (an identical tree would pass again): caches made in a pull request are not visible to the
# default branch, so it has to run when dependencies or the toolchain change, or later pull requests
# start cold. A manifest without such a change (e.g. Cargo.toml) is therefore not listed.
PROTECTED_DIRS = (".github/", ".gitea/")
PROTECTED_NAMES = frozenset((
    "action.yml", "action.yaml",
    "rust-toolchain", "rust-toolchain.toml", ".tool-versions", ".nvmrc", ".node-version",
    ".python-version", "global.json", "go.mod", "go.sum",
    "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "bun.lockb", "packages.lock.json",
))


class Doubt(Exception):
    """A reason for a full run."""


class Api:
    def __init__(self, base: str, token: str) -> None:
        self.base, self.token = base.rstrip("/"), token

    def _call(self, path: str, body: Any = None, accept: str = "application/vnd.github+json") -> str:
        request = urllib.request.Request(
            f"{self.base}/{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode()

    def get(self, path: str, raw: bool = False) -> Any:
        if raw:
            return self._call(path, accept="application/vnd.github.raw+json")
        return json.loads(self._call(path))

    def post(self, path: str, body: Dict[str, str]) -> None:
        self._call(path, body)


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def load_config(api: Any, repo: str, path: str, ref: str) -> Dict[str, Any]:
    config = json.loads(api.get(f"repos/{repo}/contents/{path}?ref={ref}", raw=True))
    if not isinstance(config, dict):
        raise Doubt("the config is not a JSON object")
    checks, authors = config.get("checks"), config.get("authors")
    wait, protected = config.get("wait_seconds", DEFAULT_WAIT_SECONDS), config.get("protected", [])
    if not (_strings(checks) and checks and not any(re.search(r"[\s,]", c) for c in checks)):
        raise Doubt("config: `checks` must be a non-empty list of job ids")
    if not (_strings(authors) and authors):
        raise Doubt("config: `authors` must be a non-empty list of logins")
    if type(wait) not in (int, float) or not 0 <= wait <= 300:
        raise Doubt("config: `wait_seconds` must be a number from 0 to 300")
    if not _strings(protected):
        raise Doubt("config: `protected` must be a list of patterns")
    return {"checks": checks, "authors": authors, "wait_seconds": wait, "protected": protected + [path]}


def is_protected(name: str, patterns: List[str]) -> bool:
    base = name.rsplit("/", 1)[-1]
    return (
        name.startswith(PROTECTED_DIRS)
        or base in PROTECTED_NAMES
        or base.endswith((".lock", ".lockfile"))
        or any(fnmatch.fnmatchcase(name, p) for p in patterns)
    )


def read_proof(
    api: Any, repo: str, event_name: str, event: Dict[str, Any], sha: str, config_path: str,
    server: str, workflow_ref: str, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> Tuple[List[str], str]:
    """(jobs that may be skipped, reason). An empty list means a full run."""
    try:
        return _read(api, repo, event_name, event, sha, config_path, server, workflow_ref, sleep, clock)
    except Doubt as doubt:
        return [], str(doubt)
    except Exception as error:  # API error or an unexpected reply
        return [], f"cannot verify: {type(error).__name__}: {error}"


def _read(api, repo, event_name, event, sha, config_path, server, workflow_ref, sleep, clock) -> Tuple[List[str], str]:
    branch = event["repository"]["default_branch"]
    if event_name != "push" or event["ref"] != f"refs/heads/{branch}" or event.get("forced"):
        raise Doubt("not a plain push to the default branch")
    commit = api.get(f"repos/{repo}/commits/{sha}")
    parents = [p["sha"] for p in commit["parents"]]
    if parents != [event["before"]]:
        raise Doubt("the push is not exactly one squashed commit")
    config = load_config(api, repo, config_path, parents[0])

    files = commit["files"]
    if len(files) >= MAX_FILES:
        raise Doubt("too many changed files to check them all")
    for item in files:
        for name in (item["filename"], item.get("previous_filename")):
            if name and is_protected(name, config["protected"]):
                raise Doubt(f"`{name}` changed: never skipped")

    if not workflow_ref.startswith(f"{repo}/"):
        raise Doubt("cannot tell which workflow is reading")
    workflow = workflow_ref[len(repo) + 1:].split("@")[0]

    # Right after a merge the pull request may not be listed yet, the status may be late and the run
    # behind it may still be finishing: those three wait; anything wrong ends the wait at once.
    deadline = clock() + config["wait_seconds"]
    head = None
    while True:
        if head is None:
            head = _merged_head(api, repo, sha, branch)
        status = None
        if head is None:
            missing = "no merged pull request for this commit"
        else:
            statuses = api.get(f"repos/{repo}/commits/{head}/statuses?per_page=100")
            status = next((s for s in statuses if s["context"] == CONTEXT), None)  # newest first
            missing = f"no `{CONTEXT}` status on the pull request head"
        if status:
            run = _proof_run(api, repo, server, status, config["authors"], head, workflow)
            if run["status"] == "completed":
                break
            missing = "the run behind the status has not finished"
        left = deadline - clock()
        if left <= 0:
            raise Doubt(missing)
        sleep(min(POLL_SECONDS, left))
    if run["conclusion"] != "success":
        raise Doubt("the run behind the status did not succeed")
    match = DESCRIPTION.fullmatch(status["description"] or "")
    if not match:
        raise Doubt(f"unreadable `{CONTEXT}` description")
    if match.group(1) != commit["commit"]["tree"]["sha"]:
        raise Doubt("the tested tree differs from the pushed tree")
    passed = match.group(2).split(",")
    skip = [c for c in config["checks"] if c in passed]
    return skip, f"the pushed tree passed these jobs in the pull request: {', '.join(skip) or '(none configured)'}"


def _merged_head(api, repo, sha, branch):
    """Head of the one pull request merged as `sha`; None when none is listed (yet)."""
    pulls = [
        p for p in api.get(f"repos/{repo}/commits/{sha}/pulls")
        if p["merge_commit_sha"] == sha and p["merged_at"] and p["base"]["ref"] == branch
    ]
    if not pulls:
        return None
    if len(pulls) > 1:
        raise Doubt("more than one merged pull request for this commit")
    head = pulls[0]["head"]
    if (head["repo"] or {}).get("full_name") != repo:
        raise Doubt("the pull request comes from a fork")
    return head["sha"]


def _proof_run(api, repo, server, status, authors, head, workflow):
    """The workflow run a status links to, when both are what this workflow would have written."""
    if status["state"] != "success":
        raise Doubt(f"the newest `{CONTEXT}` status is not a success")
    if (status["creator"] or {}).get("login") not in authors:
        raise Doubt(f"the `{CONTEXT}` status was written by an author that is not allowed")
    link = re.fullmatch(re.escape(f"{server}/{repo}/actions/runs/") + r"(\d+)", status["target_url"] or "")
    if not link:
        raise Doubt("the status does not link to a run of this repository")
    run = api.get(f"repos/{repo}/actions/runs/{link.group(1)}")
    if run["event"] != "pull_request" or run["head_sha"] != head or run["path"].split("@")[0] != workflow:
        raise Doubt("the run behind the status is not a pull_request run of this workflow on the head")
    return run


def write_proof(
    api: Any, repo: str, event_name: str, event: Dict[str, Any], sha: str, config_path: str,
    needs: Dict[str, Any], run_url: str,
) -> str:
    """Post the status when the run proves something; return what happened."""
    if event_name != "pull_request":
        return "not a pull_request run: nothing written"
    pr = event["pull_request"]
    head = pr["head"]["sha"]
    if (pr["head"]["repo"] or {}).get("full_name") != repo:
        return "a fork: nothing written"
    results = {name: job.get("result") for name, job in needs.items()}
    if not results or any(r not in ("success", "skipped") for r in results.values()):
        return "a needed job did not succeed: nothing written"
    config = load_config(api, repo, config_path, pr["base"]["sha"])
    commit = api.get(f"repos/{repo}/git/commits/{sha}")
    if head not in [p["sha"] for p in commit["parents"]]:
        return "the run's commit is not the merge commit of this head: nothing written"
    description = f"tree={commit['tree']['sha']} checks="
    names: List[str] = []
    for check in config["checks"]:  # a job that was skipped did not pass here, so it is not recorded
        if results.get(check) == "success" and len(description + ",".join(names + [check])) <= MAX_DESCRIPTION:
            names.append(check)
        elif results.get(check) == "success":
            print(f"::warning::`{check}` does not fit the status description; it will run again")
    if not names:
        return "no configured job succeeded: nothing written"
    description += ",".join(names)
    api.post(f"repos/{repo}/statuses/{head}",
             {"state": "success", "context": CONTEXT, "description": description, "target_url": run_url})
    return f"wrote `{CONTEXT}` on {head[:12]}: {description}"


def main() -> int:
    skip: List[str] = []
    try:
        env = os.environ
        with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            event = json.load(f)
        api = Api(env.get("GITHUB_API_URL") or "https://api.github.com", env["GH_TOKEN"])
        common = (api, env["REPO"], env["EVENT_NAME"], event, env["GITHUB_SHA"], env["CONFIG"])
        if env["MODE"] == "read":
            skip, reason = read_proof(
                *common, server=env["GITHUB_SERVER_URL"], workflow_ref=env["GITHUB_WORKFLOW_REF"])
            print(f"{'skip' if skip else 'full run'}: {reason}")
        elif env["MODE"] == "write":
            print(write_proof(*common, json.loads(env["NEEDS"]), env["RUN_URL"]))
        else:
            print(f"::warning::unknown mode {env['MODE']!r}")
    except Exception as error:  # never fail CI over the proof; no proof means a full run
        print(f"::warning::{CONTEXT}: {type(error).__name__}: {error}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"skip={json.dumps(skip)}\nskip-list={','.join(skip)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
