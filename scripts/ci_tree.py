#!/usr/bin/env python3
"""The `ci/tree` commit status: proof that a git tree already passed CI, so it is not tested again.

`write` (last job of a pull request run): record on the pull request's head commit the tree that was
tested (of the merge commit CI checked out) and the configured jobs that succeeded on it.
`read` (push to the default branch): report the jobs that may be skipped because the pushed tree is
exactly the recorded one, the status was written by an allowed author and the run it links to is a
successful pull_request run of this same workflow on the pull request head.

Fail closed: any doubt (no status, another tree, author or run, a fork, an API error, a change to CI,
toolchain or lock files) reports nothing, which means a full run. Neither mode fails the job.

`read` on a pull_request run accepts a local signoff instead: a `signoff/<check>` status on the head
commit, for the checks and authors under `signoff` in the config, when the tree CI checked out is the
tree of that head. It never counts on the default branch.

The config (checks, authors, wait_seconds, protected) is a JSON file read from the base branch through
the API, never from the checkout, so a change cannot widen its own rules.

Gitea Actions (`GITEA_ACTIONS=true`) runs the same checks through `GiteaApi`, with three differences of
the forge: a pull_request run checks out the head (not a merge commit), a merge may be a merge commit
whose second parent is that head, and a status written by the workflow token has no creator.

Environment: MODE (read|write), GH_TOKEN, REPO, EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_SHA, CONFIG,
NEEDS (write), RUN_URL (write), GITHUB_API_URL, GITHUB_OUTPUT, GITHUB_SERVER_URL and
GITHUB_WORKFLOW_REF (read); GITHUB_RUN_ID (read, Gitea).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Tuple

CONTEXT = "ci/tree"
SIGNOFF_CONTEXT = "signoff/"  # gh-signoff's status context is signoff/<check>
DEFAULT_WAIT_SECONDS = 15
POLL_SECONDS = 3
MAX_DESCRIPTION = 140
MAX_FILES = 300  # the commit API lists this many at most per page: more means an incomplete list
# Gitea shows no creator for the workflow token (nor for a deleted account); brackets are not allowed
# in a user name, so no account can carry this one.
GITEA_BOT = "gitea-actions[bot]"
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
    gitea = False
    auth = "Bearer"

    def __init__(self, base: str, token: str) -> None:
        self.base, self.token = base.rstrip("/"), token

    def _call(self, path: str, body: Any = None, accept: str = "application/vnd.github+json") -> str:
        request = urllib.request.Request(
            f"{self.base}/{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"{self.auth} {self.token}", "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode()

    def get(self, path: str, raw: bool = False) -> Any:
        if raw:
            return self._call(path, accept="application/vnd.github.raw+json")
        return json.loads(self._call(path))

    def post(self, path: str, body: Dict[str, str]) -> None:
        self._call(path, body)


class GiteaApi(Api):
    """Gitea's API behind the GitHub paths and reply shapes that the reader and writer use."""

    gitea = True
    auth = "token"

    def get(self, path: str, raw: bool = False) -> Any:
        _, owner, name, rest = path.split("/", 3)
        repo = f"repos/{owner}/{name}"
        if rest.startswith("contents/"):
            return self._call(f"{repo}/raw/{rest[len('contents/'):]}")
        if re.fullmatch(r"commits/[0-9a-f]{40}", rest):
            return super().get(f"{repo}/git/{rest}")
        if rest.startswith("git/commits/"):
            commit = super().get(path)
            return {"tree": commit["commit"]["tree"], "parents": commit["parents"]}
        if rest.endswith("/pulls"):
            try:
                return [super().get(f"{repo}/{rest[:-1]}")]
            except urllib.error.HTTPError as error:
                if error.code == 404:  # not listed (yet)
                    return []
                raise
        if "/statuses?" in rest:  # the newest status of each context
            combined = super().get(f"{repo}/{rest.split('/statuses?')[0]}/status?limit=50")
            return [
                {"context": s["context"], "state": s["status"], "creator": s.get("creator") or {"login": GITEA_BOT},
                 "target_url": s.get("target_url"), "description": s.get("description")}
                for s in combined.get("statuses") or []
            ]
        return super().get(path)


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
    only_when = config.get("only_when", {})
    if not (isinstance(only_when, dict) and all(
            isinstance(v, dict) and v and all(isinstance(x, str) for x in v.values()) for v in only_when.values())):
        raise Doubt("config: `only_when` must map job ids to required output values")
    return {"checks": checks, "authors": authors, "wait_seconds": wait, "protected": protected + [path],
            "only_when": only_when, "signoff": config.get("signoff")}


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
    run_id: str = "",
) -> Tuple[List[str], str]:
    """(jobs that may be skipped, reason). An empty list means a full run."""
    try:
        return _read(api, repo, event_name, event, sha, config_path, server.rstrip("/"), workflow_ref, sleep, clock,
                     run_id)
    except Doubt as doubt:
        return [], str(doubt)
    except Exception as error:  # API error or an unexpected reply
        return [], f"cannot verify: {type(error).__name__}: {error}"


def _read(api, repo, event_name, event, sha, config_path, server, workflow_ref, sleep, clock,
          run_id) -> Tuple[List[str], str]:
    if event_name == "pull_request":
        return _read_signoff(api, repo, event, sha, config_path, sleep, clock)
    branch = event["repository"]["default_branch"]
    if event_name != "push" or event["ref"] != f"refs/heads/{branch}" or event.get("forced"):
        raise Doubt("not a plain push to the default branch")
    commit = api.get(f"repos/{repo}/commits/{sha}")
    parents = [p["sha"] for p in commit["parents"]]
    gitea = getattr(api, "gitea", False)
    if parents[:1] != [event["before"]] or len(parents) > (2 if gitea else 1):
        raise Doubt("the push is not exactly one squashed commit")
    config = load_config(api, repo, config_path, parents[0])

    files = commit["files"]
    if len(files) >= MAX_FILES:
        raise Doubt("too many changed files to check them all")
    for item in files:
        for name in (item["filename"], item.get("previous_filename")):
            if name and is_protected(name, config["protected"]):
                raise Doubt(f"`{name}` changed: never skipped")

    if gitea:  # no GITHUB_WORKFLOW_REF there: ask which file this run is
        workflow = api.get(f"repos/{repo}/actions/runs/{int(run_id)}")["path"].split("@")[0]
    elif not workflow_ref.startswith(f"{repo}/"):
        raise Doubt("cannot tell which workflow is reading")
    else:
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
        elif len(parents) == 2 and parents[1] != head:
            raise Doubt("the merge commit's second parent is not the pull request head")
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


def _read_signoff(api, repo, event, sha, config_path, sleep, clock) -> Tuple[List[str], str]:
    pr = event["pull_request"]
    head = pr["head"]["sha"]
    if (pr["head"]["repo"] or {}).get("full_name") != repo:
        raise Doubt("the pull request comes from a fork")
    config = load_config(api, repo, config_path, pr["base"]["sha"])
    signoff = config["signoff"]
    if signoff is None:
        raise Doubt("no `signoff` list in the config of the base branch")
    checks, authors = (signoff.get("checks"), signoff.get("authors")) if isinstance(signoff, dict) else (None, None)
    if not (isinstance(checks, dict) and checks and _strings(authors) and authors):
        raise Doubt("config: `signoff` needs `checks` (an object) and `authors`")

    files: List[Dict[str, Any]] = []
    page = 1
    while True:
        batch = api.get(f"repos/{repo}/pulls/{int(pr['number'])}/files?per_page=100&page={page}")
        files += batch
        if len(files) >= MAX_FILES:
            raise Doubt("too many changed files to check them all")
        if len(batch) < 100:
            break
        page += 1
    for item in files:
        for name in (item["filename"], item.get("previous_filename")):
            if name and is_protected(name, config["protected"]):
                raise Doubt(f"`{name}` changed: never skipped")

    # CI tests what it checked out: GitHub the merge commit of the head and the base, Gitea the head.
    tested = api.get(f"repos/{repo}/git/commits/{sha}")
    if getattr(api, "gitea", False):
        if sha != head:
            raise Doubt("the run's commit is not this head")
    else:
        if head not in [p["sha"] for p in tested["parents"]]:
            raise Doubt("the run's commit is not the merge commit of this head")
        if tested["tree"]["sha"] != api.get(f"repos/{repo}/git/commits/{head}")["tree"]["sha"]:
            raise Doubt("the branch is behind its base: the signed tree differs from the tested tree")

    deadline = clock() + config["wait_seconds"]
    while True:
        statuses = api.get(f"repos/{repo}/commits/{head}/statuses?per_page=100")
        newest = {check: next((s for s in statuses if s["context"] == SIGNOFF_CONTEXT + check), None)  # newest first
                  for check in checks}
        left = deadline - clock()
        if all(newest.values()) or left <= 0:
            break
        sleep(min(POLL_SECONDS, left))
    skip = [check for check, status in newest.items()
            if status and status["state"] == "success" and (status["creator"] or {}).get("login") in authors]
    if not skip:
        raise Doubt("no valid signoff on the pull request head")
    return skip, f"signed off on the pull request head: {', '.join(skip)}"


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
    if getattr(api, "gitea", False):
        if sha != head:
            return "the run's commit is not this head: nothing written"
    elif head not in [p["sha"] for p in commit["parents"]]:
        return "the run's commit is not the merge commit of this head: nothing written"
    description = f"tree={commit['tree']['sha']} checks="
    names: List[str] = []
    for check in config["checks"]:  # a job that was skipped did not pass here, so it is not recorded
        outputs = needs.get(check, {}).get("outputs") or {}
        if any(outputs.get(k) != v for k, v in config["only_when"].get(check, {}).items()):
            continue  # it left something out in this run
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
        forge = GiteaApi if env.get("GITEA_ACTIONS") == "true" else Api
        api = forge(env.get("GITHUB_API_URL") or "https://api.github.com", env["GH_TOKEN"])
        common = (api, env["REPO"], env["EVENT_NAME"], event, env["GITHUB_SHA"], env["CONFIG"])
        if env["MODE"] == "read":
            skip, reason = read_proof(
                *common, server=env["GITHUB_SERVER_URL"], workflow_ref=env.get("GITHUB_WORKFLOW_REF", ""),
                run_id=env.get("GITHUB_RUN_ID", ""))
            print(f"{'skip' if skip else 'full run'}: {reason}")
        elif env["MODE"] == "write":
            run_url = re.sub(r"(?<!:)//+", "/", env["RUN_URL"])  # Gitea's server_url ends with a slash
            print(write_proof(*common, json.loads(env["NEEDS"]), run_url))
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
