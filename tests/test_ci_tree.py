import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import ci_tree  # noqa: E402

REPO = "owner/repo"
BOT = "github-actions[bot]"
SHA, PARENT, HEAD, MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
TREE, OTHER = "1" * 40, "2" * 40
CONFIG = {"checks": ["test-linux", "test-windows"], "authors": [BOT], "wait_seconds": 0}


class FakeApi:
    """Answers by path; a missing path or an Exception value raises, like a failing API."""

    def __init__(self, routes):
        self.routes, self.posts, self.asked = routes, [], []

    def get(self, path, raw=False):
        self.asked.append(path)
        value = self.routes[path]
        if isinstance(value, list) and value and isinstance(value[0], Step):
            value = value.pop(0).value if len(value) > 1 else value[0].value
        if isinstance(value, Exception):
            raise value
        return value

    def post(self, path, body):
        if isinstance(self.routes.get(path), Exception):
            raise self.routes[path]
        self.posts.append((path, body))


class Step:
    def __init__(self, value):
        self.value = value


SERVER = "https://github.com"
RUN_URL = f"{SERVER}/{REPO}/actions/runs/7"
WORKFLOW_REF = f"{REPO}/.github/workflows/ci.yml@refs/heads/main"
RUN_PATH = f"repos/{REPO}/actions/runs/7"


def run(**changes):
    return dict({"event": "pull_request", "head_sha": HEAD, "path": ".github/workflows/ci.yml",
                 "status": "completed", "conclusion": "success"}, **changes)


def status(tree=TREE, checks="test-linux,test-windows", author=BOT, state="success", context="ci/tree",
           url=RUN_URL):
    return {"context": context, "state": state, "creator": {"login": author}, "target_url": url,
            "description": f"tree={tree} checks={checks}"}


CONFIG_PATH = f"repos/{REPO}/contents/.github/ci-proof.json?ref={PARENT}"
COMMIT_PATH = f"repos/{REPO}/commits/{SHA}"
PULLS_PATH = f"repos/{REPO}/commits/{SHA}/pulls"
STATUS_PATH = f"repos/{REPO}/commits/{HEAD}/statuses?per_page=100"


def routes(files=("src/main.rs",), statuses=None, config=None, head_repo=REPO, parents=(PARENT,), pulls=None, tree=TREE, proof_run=None):
    pull = {"merge_commit_sha": SHA, "merged_at": "2026-01-01T00:00:00Z", "base": {"ref": "main"},
            "head": {"sha": HEAD, "repo": {"full_name": head_repo} if head_repo else None}}
    return {
        COMMIT_PATH: {"commit": {"tree": {"sha": tree}}, "parents": [{"sha": p} for p in parents],
                      "files": [{"filename": f} for f in files]},
        CONFIG_PATH: json.dumps(CONFIG if config is None else config),
        PULLS_PATH: [pull] if pulls is None else pulls,
        STATUS_PATH: [status()] if statuses is None else statuses,
        RUN_PATH: run() if proof_run is None else proof_run,
    }


def push(**extra):
    event = {"ref": "refs/heads/main", "before": PARENT, "after": SHA,
             "repository": {"default_branch": "main"}}
    event.update(extra)
    return event


def read(api, event=None, event_name="push", **kw):
    kw.setdefault("workflow_ref", WORKFLOW_REF)
    return ci_tree.read_proof(api, REPO, event_name, event or push(), SHA, ".github/ci-proof.json",
                              server=SERVER, **kw)[0]


class ReadTest(unittest.TestCase):
    def assertFull(self, api, **kw):
        self.assertEqual(read(api, **kw), [])

    def test_valid_proof_skips_the_recorded_checks(self):
        self.assertEqual(read(FakeApi(routes())), ["test-linux", "test-windows"])

    def test_only_recorded_and_configured_checks_are_skipped(self):
        api = FakeApi(routes(statuses=[status(checks="test-windows,unlisted")]))
        self.assertEqual(read(api), ["test-windows"])

    def test_wrong_tree(self):
        self.assertFull(FakeApi(routes(statuses=[status(tree=OTHER)])))

    def test_wrong_author(self):
        self.assertFull(FakeApi(routes(statuses=[status(author="someone")])))

    def test_newest_status_decides(self):
        self.assertFull(FakeApi(routes(statuses=[status(author="someone"), status()])))
        self.assertFull(FakeApi(routes(statuses=[status(state="failure"), status()])))

    def test_other_context_and_bad_description(self):
        self.assertFull(FakeApi(routes(statuses=[status(context="signoff/test-linux")])))
        bad = dict(status(), description=f"tree {TREE}")
        self.assertFull(FakeApi(routes(statuses=[bad])))

    def test_api_error_anywhere(self):
        for path in (COMMIT_PATH, CONFIG_PATH, PULLS_PATH, STATUS_PATH, RUN_PATH):
            with self.subTest(path=path):
                broken = routes()
                broken[path] = OSError("HTTP 500")
                self.assertFull(FakeApi(broken))

    def test_fork(self):
        self.assertFull(FakeApi(routes(head_repo="stranger/repo")))
        self.assertFull(FakeApi(routes(head_repo=None)))

    def test_no_or_ambiguous_pull_request(self):
        pull = routes()[PULLS_PATH][0]
        for pulls in ([], [pull, pull], [dict(pull, merge_commit_sha=OTHER)], [dict(pull, merged_at=None)],
                      [dict(pull, base={"ref": "dev"})]):
            self.assertFull(FakeApi(routes(pulls=pulls)))

    def test_protected_files_are_never_skipped(self):
        for name in (".github/workflows/ci.yml", ".github/ci-proof.json", ".github/signoff.json",
                     ".gitea/workflows/ci.yml", "check/action.yml", "rust-toolchain.toml", "rust-toolchain",
                     "Cargo.lock", "web/package-lock.json", "go.sum", "pnpm-lock.yaml"):
            with self.subTest(name=name):
                self.assertFull(FakeApi(routes(files=["src/a.rs", name])))

    def test_protected_rename_source_and_configured_pattern(self):
        renamed = routes()
        renamed[COMMIT_PATH]["files"] = [{"filename": "old.txt", "previous_filename": "Cargo.lock"}]
        self.assertFull(FakeApi(renamed))
        config = dict(CONFIG, protected=["tools/signoff*"])
        self.assertFull(FakeApi(routes(files=["tools/signoff.list"], config=config)))

    def test_too_many_files(self):
        self.assertFull(FakeApi(routes(files=[f"f{i}" for i in range(300)])))

    def test_bad_config(self):
        for config in ([], {}, {"checks": ["a"]}, {"authors": [BOT]}, dict(CONFIG, checks="test-linux"),
                       dict(CONFIG, authors=[]), dict(CONFIG, wait_seconds="1"), dict(CONFIG, protected="x"),
                       dict(CONFIG, checks=["a,b"])):
            with self.subTest(config=config):
                self.assertFull(FakeApi(routes(config=config)))

    def test_only_a_plain_push_of_one_commit_to_the_default_branch(self):
        self.assertFull(FakeApi(routes()), event_name="pull_request")
        for event in (push(ref="refs/heads/dev"), push(ref="refs/tags/v1"), push(forced=True), push(before=OTHER)):
            self.assertFull(FakeApi(routes()), event=event)
        self.assertFull(FakeApi(routes(parents=(PARENT, OTHER))))

    def test_waits_for_a_late_status_then_gives_up(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        config = dict(CONFIG, wait_seconds=15)
        late = FakeApi(routes(config=config, statuses=[Step([]), Step([status()])]))
        self.assertEqual(read(late, sleep=sleep, clock=lambda: now[0]), ["test-linux", "test-windows"])
        now[0] = 0.0
        never = FakeApi(routes(config=config, statuses=[]))
        self.assertEqual(read(never, sleep=sleep, clock=lambda: now[0]), [])
        self.assertEqual(now[0], 15)

    def clocked(self, **kw):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        api = FakeApi(routes(config=dict(CONFIG, wait_seconds=15), **kw))
        return read(api, sleep=sleep, clock=lambda: now[0]), now[0]

    def test_run_behind_the_status_must_match(self):
        for name, changes in {
            "another workflow": {"path": ".github/workflows/other.yml"},
            "another head": {"head_sha": OTHER},
            "another event": {"event": "push"},
            "cancelled": {"conclusion": "cancelled"},
            "failed": {"conclusion": "failure"},
        }.items():
            with self.subTest(name):
                self.assertFull(FakeApi(routes(proof_run=run(**changes))))

    def test_path_with_a_ref_suffix(self):
        api = FakeApi(routes(proof_run=run(path=".github/workflows/ci.yml@main")))
        self.assertEqual(read(api), ["test-linux", "test-windows"])

    def test_unknown_reading_workflow(self):
        self.assertFull(FakeApi(routes()), workflow_ref="stranger/repo/.github/workflows/ci.yml@x")
        self.assertFull(FakeApi(routes()), workflow_ref="")

    def test_foreign_target_url(self):
        for url in (None, "", f"{SERVER}/stranger/repo/actions/runs/7", f"https://evil.invalid/{REPO}/actions/runs/7",
                    f"{RUN_URL}/../8", f"{SERVER}/{REPO}/actions/runs/x"):
            with self.subTest(url=url):
                self.assertFull(FakeApi(routes(statuses=[status(url=url)])))

    def test_run_that_completes_during_the_wait(self):
        running = run(status="in_progress", conclusion=None)
        skip, waited = self.clocked(proof_run=[Step(running), Step(run())])
        self.assertEqual(skip, ["test-linux", "test-windows"])
        self.assertGreater(waited, 0)
        self.assertEqual(self.clocked(proof_run=running), ([], 15))

    def test_pull_request_listed_late(self):
        pull = routes()[PULLS_PATH][0]
        skip, waited = self.clocked(pulls=[Step([]), Step([pull])])
        self.assertEqual(skip, ["test-linux", "test-windows"])
        self.assertGreater(waited, 0)
        self.assertEqual(self.clocked(pulls=[]), ([], 15))


def pr_event(head_repo=REPO):
    return {"pull_request": {"head": {"sha": HEAD, "repo": {"full_name": head_repo}}, "base": {"sha": PARENT}}}


def write_routes(config=None):
    return {CONFIG_PATH: json.dumps(config or CONFIG),
            f"repos/{REPO}/git/commits/{MERGE}": {"tree": {"sha": TREE}, "parents": [{"sha": PARENT}, {"sha": HEAD}]}}


NEEDS = {"test-linux": {"result": "success"}, "test-windows": {"result": "success"}, "lint": {"result": "success"}}


def write(api, needs=NEEDS, event=None, event_name="pull_request"):
    return ci_tree.write_proof(api, REPO, event_name, event or pr_event(), MERGE, ".github/ci-proof.json", needs,
                               RUN_URL)


class WriteTest(unittest.TestCase):
    def test_writes_tree_of_the_tested_merge_commit_on_the_head(self):
        api = FakeApi(write_routes())
        write(api)
        self.assertEqual(api.posts, [(f"repos/{REPO}/statuses/{HEAD}", {
            "state": "success", "context": "ci/tree", "target_url": RUN_URL,
            "description": f"tree={TREE} checks=test-linux,test-windows"})])

    def test_written_status_is_accepted_by_the_reader(self):
        api = FakeApi(write_routes())
        write(api)
        body = dict(api.posts[0][1], creator={"login": BOT})
        self.assertEqual(read(FakeApi(routes(statuses=[body]))), ["test-linux", "test-windows"])

    def test_a_skipped_check_is_not_recorded(self):
        api = FakeApi(write_routes())
        write(api, dict(NEEDS, **{"test-linux": {"result": "skipped"}}))
        self.assertEqual(api.posts[0][1]["description"], f"tree={TREE} checks=test-windows")

    def test_long_list_is_cut_at_whole_names(self):
        names = [f"a-rather-long-check-name-{i}" for i in range(6)]
        api = FakeApi(write_routes(dict(CONFIG, checks=names)))
        write(api, {n: {"result": "success"} for n in names})
        description = api.posts[0][1]["description"]
        self.assertLessEqual(len(description), 140)
        recorded = description.split("checks=")[1].split(",")
        self.assertTrue(recorded and set(recorded) < set(names))

    def test_writes_nothing(self):
        cases = {
            "fork": dict(event=pr_event("stranger/repo")),
            "not a pull request": dict(event_name="pull_request_target"),
            "failed job": dict(needs=dict(NEEDS, lint={"result": "failure"})),
            "cancelled job": dict(needs=dict(NEEDS, lint={"result": "cancelled"})),
            "nothing passed": dict(needs={"lint": {"result": "success"}}),
            "no needs": dict(needs={}),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                api = FakeApi(write_routes())
                write(api, **kw)
                self.assertEqual(api.posts, [])

    def test_merge_commit_must_contain_the_head(self):
        other = write_routes()
        other[f"repos/{REPO}/git/commits/{MERGE}"]["parents"] = [{"sha": PARENT}]
        api = FakeApi(other)
        write(api)
        self.assertEqual(api.posts, [])


G_SERVER = "https://git.example.org"
G_BOT = "gitea-actions[bot]"
G_RUN_URL = f"{G_SERVER}/{REPO}/actions/runs/7"
G_CONFIG = dict(CONFIG, authors=[G_BOT])
G_CONFIG_PATH = f"repos/{REPO}/raw/.github/ci-proof.json?ref={PARENT}"
G_COMMIT = f"repos/{REPO}/git/commits/{SHA}"
G_PULL = f"repos/{REPO}/commits/{SHA}/pull"
G_STATUS = f"repos/{REPO}/commits/{HEAD}/status?limit=50"
G_OWN_RUN = f"repos/{REPO}/actions/runs/9"


class FakeGitea(ci_tree.GiteaApi):
    """The real path and shape translation over canned Gitea replies."""

    def __init__(self, routes):
        super().__init__("https://git.example.org/api/v1", "t")
        self.routes, self.posts = routes, []

    def _call(self, path, body=None, accept=""):
        if body is not None:
            self.posts.append((path, body))
            return "{}"
        if path not in self.routes:
            raise urllib.error.HTTPError(path, 404, "not found", {}, None)
        value = self.routes[path]
        return value if isinstance(value, str) else json.dumps(value)


def g_status(creator=None, state="success", tree=TREE, url=G_RUN_URL):
    return {"context": "ci/tree", "status": state, "creator": creator, "target_url": url,
            "description": f"tree={tree} checks=test-linux,test-windows"}


def g_run(**changes):
    return dict(run(path="ci.yml@refs/pull/3/head"), **changes)


def g_routes(parents=(PARENT, HEAD), statuses=None, proof_run=None, files=("src/main.rs",), pull=True):
    routes = {
        G_COMMIT: {"commit": {"tree": {"sha": TREE}}, "parents": [{"sha": p} for p in parents],
                   "files": [{"filename": f, "status": "modified"} for f in files]},
        G_CONFIG_PATH: json.dumps(G_CONFIG),
        G_STATUS: {"statuses": [g_status()] if statuses is None else statuses},
        f"repos/{REPO}/actions/runs/7": g_run() if proof_run is None else proof_run,
        G_OWN_RUN: g_run(path="ci.yml@refs/heads/main", event="push", head_sha=SHA),
    }
    if pull:
        routes[G_PULL] = {"merge_commit_sha": SHA, "merged_at": "2026-01-01T00:00:00Z", "base": {"ref": "main"},
                          "head": {"sha": HEAD, "repo": {"full_name": REPO}}}
    return routes


def g_read(api, server=G_SERVER + "/"):
    return ci_tree.read_proof(api, REPO, "push", push(), SHA, ".github/ci-proof.json", server=server,
                              workflow_ref="", run_id="9")[0]


class GiteaTest(unittest.TestCase):
    def test_merge_commit_and_squash_are_accepted(self):
        for parents in ((PARENT, HEAD), (PARENT,)):
            with self.subTest(parents=parents):
                self.assertEqual(g_read(FakeGitea(g_routes(parents=parents))), ["test-linux", "test-windows"])

    def test_full_run(self):
        cases = {
            "second parent is not the head": g_routes(parents=(PARENT, OTHER)),
            "another first parent": g_routes(parents=(OTHER, HEAD)),
            "written by a person": g_routes(statuses=[g_status(creator={"login": "someone"})]),
            "a person named like the bot": g_routes(statuses=[g_status(creator={"login": "gitea-actions"})]),
            "failed status": g_routes(statuses=[g_status(state="failure")]),
            "another tree": g_routes(statuses=[g_status(tree=OTHER)]),
            "no status": g_routes(statuses=[]),
            "no pull request": g_routes(pull=False),
            "another workflow": g_routes(proof_run=g_run(path="other.yml@refs/pull/3/head")),
            "push run": g_routes(proof_run=g_run(event="push")),
            "failed run": g_routes(proof_run=g_run(conclusion="failure")),
            "workflow changed": g_routes(files=(".gitea/workflows/ci.yml",)),
        }
        for name, routes in cases.items():
            with self.subTest(name):
                self.assertEqual(g_read(FakeGitea(routes)), [])

    def test_unreadable_own_run(self):
        routes = g_routes()
        del routes[G_OWN_RUN]
        self.assertEqual(g_read(FakeGitea(routes)), [])

    def test_write_records_the_head_that_was_checked_out(self):
        api = FakeGitea({G_CONFIG_PATH: json.dumps(G_CONFIG),
                         f"repos/{REPO}/git/commits/{HEAD}": {"commit": {"tree": {"sha": TREE}},
                                                              "parents": [{"sha": PARENT}]}})
        ci_tree.write_proof(api, REPO, "pull_request", pr_event(), HEAD, ".github/ci-proof.json", NEEDS, G_RUN_URL)
        self.assertEqual(api.posts, [(f"repos/{REPO}/statuses/{HEAD}", {
            "state": "success", "context": "ci/tree", "target_url": G_RUN_URL,
            "description": f"tree={TREE} checks=test-linux,test-windows"})])

    def test_write_refuses_another_commit(self):
        api = FakeGitea({G_CONFIG_PATH: json.dumps(G_CONFIG),
                         f"repos/{REPO}/git/commits/{MERGE}": {"commit": {"tree": {"sha": TREE}},
                                                               "parents": [{"sha": PARENT}, {"sha": HEAD}]}})
        ci_tree.write_proof(api, REPO, "pull_request", pr_event(), MERGE, ".github/ci-proof.json", NEEDS, G_RUN_URL)
        self.assertEqual(api.posts, [])

    def test_main_picks_gitea_and_normalises_the_run_url(self):
        seen = {}

        def fake_write(api, *args):
            seen["api"], seen["url"] = api, args[-1]
            return "ok"

        with tempfile.TemporaryDirectory() as tmp:
            event = os.path.join(tmp, "event.json")
            with open(event, "w") as f:
                json.dump(pr_event(), f)
            env = {"MODE": "write", "GITEA_ACTIONS": "true", "GITHUB_EVENT_PATH": event, "GH_TOKEN": "t",
                   "GITHUB_API_URL": "https://git.example.org/api/v1", "REPO": REPO, "EVENT_NAME": "pull_request",
                   "GITHUB_SHA": HEAD, "CONFIG": "c", "NEEDS": "{}",
                   "RUN_URL": f"{G_SERVER}//{REPO}/actions/runs/7"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(ci_tree, "write_proof", fake_write):
                ci_tree.main()
        self.assertIsInstance(seen["api"], ci_tree.GiteaApi)
        self.assertEqual(seen["url"], G_RUN_URL)


class MainTest(unittest.TestCase):
    """The step never fails CI, and an error always means an empty skip list."""

    def run_main(self, env):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            with mock.patch.dict(os.environ, dict(env, GITHUB_OUTPUT=out), clear=True):
                self.assertEqual(ci_tree.main(), 0)
            with open(out) as f:
                return f.read()

    def test_missing_environment(self):
        self.assertEqual(self.run_main({"MODE": "read"}), "skip=[]\nskip-list=\n")
        self.assertEqual(self.run_main({"MODE": "write"}), "skip=[]\nskip-list=\n")
        self.assertEqual(self.run_main({}), "skip=[]\nskip-list=\n")

PR_FILES = f"repos/{REPO}/pulls/5/files?per_page=100&page=1"
MERGE_PATH = f"repos/{REPO}/git/commits/{MERGE}"
HEAD_PATH = f"repos/{REPO}/git/commits/{HEAD}"
S_STATUS = f"repos/{REPO}/commits/{HEAD}/statuses?per_page=100"
S_CONFIG = dict(CONFIG, signoff={"authors": ["dev"], "checks": {"test-linux": ["make test"]}})


def signoff(author="dev", state="success", context="signoff/test-linux"):
    return {"context": context, "state": state, "creator": {"login": author}, "target_url": None,
            "description": "dev signed off"}


def signed(config=S_CONFIG, statuses=None, files=("src/a.rs",), merge_tree=TREE, parents=(PARENT, HEAD)):
    return {
        CONFIG_PATH: json.dumps(config),
        PR_FILES: [{"filename": f} for f in files],
        MERGE_PATH: {"tree": {"sha": merge_tree}, "parents": [{"sha": p} for p in parents]},
        HEAD_PATH: {"tree": {"sha": TREE}, "parents": []},
        S_STATUS: [signoff()] if statuses is None else statuses,
    }


def pr_read(api, head_repo=REPO, **kw):
    event = dict(pr_event(head_repo), repository={"default_branch": "main"})
    event["pull_request"]["number"] = 5
    return ci_tree.read_proof(api, REPO, "pull_request", event, MERGE, ".github/ci-proof.json",
                              server=SERVER, workflow_ref=WORKFLOW_REF, **kw)[0]


class SignoffTest(unittest.TestCase):
    def test_a_valid_signoff_skips_the_listed_check(self):
        self.assertEqual(pr_read(FakeApi(signed())), ["test-linux"])

    def test_full_run(self):
        cases = {
            "no status": signed(statuses=[]),
            "other author": signed(statuses=[signoff(author="someone")]),
            "failed": signed(statuses=[signoff(state="failure")]),
            "newest decides": signed(statuses=[signoff(state="pending"), signoff()]),
            "unlisted check": signed(statuses=[signoff(context="signoff/test-windows")]),
            "branch behind the base": signed(merge_tree=OTHER),
            "merge commit of another head": signed(parents=(PARENT, OTHER)),
            "workflow changed": signed(files=(".github/workflows/ci.yml",)),
            "signoff list changed": signed(files=(".github/ci-proof.json",)),
            "lock file changed": signed(files=("Cargo.lock",)),
            "toolchain changed": signed(files=("rust-toolchain.toml",)),
            "no signoff list": signed(config=CONFIG),
            "bad signoff list": signed(config=dict(CONFIG, signoff={"checks": ["a"], "authors": ["dev"]})),
            "no authors": signed(config=dict(CONFIG, signoff={"checks": {"test-linux": []}, "authors": []})),
        }
        for name, routes in cases.items():
            with self.subTest(name):
                self.assertEqual(pr_read(FakeApi(routes)), [])

    def test_fork_and_api_error(self):
        self.assertEqual(pr_read(FakeApi(signed()), head_repo="stranger/repo"), [])
        for path in signed():
            with self.subTest(path=path):
                broken = signed()
                broken[path] = OSError("HTTP 500")
                self.assertEqual(pr_read(FakeApi(broken)), [])

    def test_waits_for_a_late_status(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        config = dict(S_CONFIG, wait_seconds=15)
        late = FakeApi(signed(config=config, statuses=[Step([]), Step([signoff()])]))
        self.assertEqual(pr_read(late, sleep=sleep, clock=lambda: now[0]), ["test-linux"])
        now[0] = 0.0
        self.assertEqual(pr_read(FakeApi(signed(config=config, statuses=[])), sleep=sleep, clock=lambda: now[0]), [])
        self.assertEqual(now[0], 15)

    def test_a_signoff_never_lets_the_default_branch_skip(self):
        # A false signoff is caught by the full run on the default branch.
        api = FakeApi(routes(config=S_CONFIG, statuses=[signoff()]))
        self.assertEqual(read(api), [])

    def test_gitea_tests_the_head_itself(self):
        base = f"repos/{REPO}"
        api = FakeGitea({
            G_CONFIG_PATH: json.dumps(S_CONFIG),
            f"{base}/pulls/5/files?per_page=100&page=1": [{"filename": "src/a.rs"}],
            f"{base}/git/commits/{HEAD}": {"commit": {"tree": {"sha": TREE}}, "parents": [{"sha": PARENT}]},
            G_STATUS: {"statuses": [{"context": "signoff/test-linux", "status": "success",
                                     "creator": {"login": "dev"}, "description": "", "target_url": ""}]},
        })
        event = dict(pr_event(), repository={"default_branch": "main"})
        event["pull_request"]["number"] = 5
        skip = ci_tree.read_proof(api, REPO, "pull_request", event, HEAD, ".github/ci-proof.json",
                                  server=G_SERVER, workflow_ref="")[0]
        self.assertEqual(skip, ["test-linux"])


class OnlyWhenTest(unittest.TestCase):
    CONFIG = dict(CONFIG, only_when={"test-linux": {"ui": "run"}})

    def recorded(self, outputs):
        api = FakeApi(write_routes(self.CONFIG))
        needs = dict(NEEDS, **{"test-linux": {"result": "success", "outputs": outputs}})
        write(api, needs)
        return api.posts[0][1]["description"].split("checks=")[1]

    def test_a_job_that_ran_in_full_is_recorded(self):
        self.assertEqual(self.recorded({"ui": "run"}), "test-linux,test-windows")

    def test_a_job_that_left_tests_out_is_not_recorded(self):
        for outputs in ({"ui": "skip"}, {}):
            with self.subTest(outputs=outputs):
                self.assertEqual(self.recorded(outputs), "test-windows")

    def test_bad_only_when_writes_nothing(self):
        api = FakeApi(write_routes(dict(CONFIG, only_when={"test-linux": "run"})))
        with self.assertRaises(ci_tree.Doubt):
            write(api)
        self.assertEqual(api.posts, [])

if __name__ == "__main__":
    unittest.main()
