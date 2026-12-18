"""Tests for scripts/code_review_gate.py: green only when the head commit carries a review marker."""
import importlib.util
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "code_review_gate", Path(__file__).parent.parent / "scripts" / "code_review_gate.py"
)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

HEAD = "0123456789abcdef0123456789abcdef01234567"
OLD = "fedcba9876543210fedcba9876543210fedcba98"
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")


def pr(**changes):
    base = {
        "number": 7,
        "title": "fix: something",
        "user": {"login": "owner"},
        "author_association": "OWNER",
        "head": {"sha": HEAD, "ref": "fix/something"},
    }
    base.update(changes)
    return base


def marker(sha=HEAD, association="OWNER"):
    return {"author_association": association, "body": f"<!-- code-review: done --> head {sha}: findings fixed"}


class ExemptTests(unittest.TestCase):
    def test_dependabot_passes_automatically(self):
        for login in ("dependabot[bot]", "app/dependabot"):
            with self.subTest(login=login):
                self.assertIsNotNone(gate.exempt_reason(pr(user={"login": login})))

    def test_a_release_pull_request_passes_automatically(self):
        self.assertIsNotNone(gate.exempt_reason(pr(title="chore(release): v1.2.3")))
        self.assertIsNotNone(gate.exempt_reason(pr(head={"sha": HEAD, "ref": "release/next"})))

    def test_an_ordinary_pull_request_is_not_exempt(self):
        self.assertIsNone(gate.exempt_reason(pr()))
        self.assertIsNone(gate.exempt_reason(pr(title="docs: explain chore(release) pull requests")))


class DecideTests(unittest.TestCase):
    def test_a_marker_for_the_head_passes(self):
        ok, reason = gate.decide(pr(), [marker()], TRUSTED)
        self.assertTrue(ok, reason)

    def test_no_marker_fails(self):
        ok, reason = gate.decide(pr(), [], TRUSTED)
        self.assertFalse(ok)
        self.assertIn("code-review: done", reason)

    def test_a_new_push_resets_the_marker(self):
        ok, reason = gate.decide(pr(), [marker(sha=OLD)], TRUSTED)
        self.assertFalse(ok)
        self.assertIn(HEAD[:12], reason)

    def test_an_untrusted_author_does_not_count(self):
        self.assertFalse(gate.decide(pr(), [marker(association="NONE")], TRUSTED)[0])
        self.assertFalse(gate.decide(pr(), [marker(association="CONTRIBUTOR")], TRUSTED)[0])

    def test_trusted_associations_are_configurable(self):
        self.assertFalse(gate.decide(pr(), [marker(association="MEMBER")], ("OWNER",))[0])
        self.assertTrue(gate.decide(pr(), [marker(association="MEMBER")], ("OWNER", "MEMBER"))[0])

    def test_the_marker_must_open_the_comment_and_name_the_full_sha(self):
        quoted = {"author_association": "OWNER", "body": f"once fixed post <!-- code-review: done --> head {HEAD}"}
        self.assertFalse(gate.decide(pr(), [quoted], TRUSTED)[0])
        self.assertFalse(gate.decide(pr(), [marker(sha=HEAD[:12])], TRUSTED)[0])

    def test_an_exempt_pull_request_needs_no_comments(self):
        ok, reason = gate.decide(pr(user={"login": "dependabot[bot]"}), [], TRUSTED)
        self.assertTrue(ok)
        self.assertIn("Dependabot", reason)


class FakeGit:
    """Stands in for GitRepo: `ancestry` is a set of (ancestor, descendant); `ids` maps commit -> change id."""

    def __init__(self, ancestry=(), ids=None, broken=False):
        self.ancestry, self.ids, self.broken = set(ancestry), ids or {}, broken

    def is_ancestor(self, ancestor, descendant):
        if self.broken:
            raise gate.GitError("no history")
        return (ancestor, descendant) in self.ancestry

    def change_id(self, commit):
        if self.broken:
            raise gate.GitError("no history")
        return self.ids.get(commit)


class BaseMergeTests(unittest.TestCase):
    def decide(self, git, comments=None, **kw):
        return gate.decide(pr(**kw), comments if comments is not None else [marker(sha=OLD)], TRUSTED, git)

    def test_a_marker_for_an_ancestor_with_the_same_change_passes(self):
        git = FakeGit({(OLD, HEAD)}, {OLD: "p1", HEAD: "p1"})
        ok, reason = self.decide(git)
        self.assertTrue(ok, reason)
        self.assertIn(OLD[:12], reason)

    def test_a_changed_diff_fails(self):
        git = FakeGit({(OLD, HEAD)}, {OLD: "p1", HEAD: "p2"})
        self.assertFalse(self.decide(git)[0])

    def test_a_marker_for_a_commit_that_is_not_an_ancestor_fails(self):
        git = FakeGit(set(), {OLD: "p1", HEAD: "p1"})
        self.assertFalse(self.decide(git)[0])

    def test_a_missing_change_id_fails(self):
        git = FakeGit({(OLD, HEAD)}, {})
        self.assertFalse(self.decide(git)[0])

    def test_an_untrusted_marker_does_not_count_even_with_the_same_change(self):
        git = FakeGit({(OLD, HEAD)}, {OLD: "p1", HEAD: "p1"})
        self.assertFalse(self.decide(git, [marker(sha=OLD, association="NONE")])[0])

    def test_unreadable_history_fails_closed(self):
        self.assertFalse(self.decide(FakeGit(broken=True))[0])

    def test_without_git_the_strict_rule_applies(self):
        self.assertFalse(gate.decide(pr(), [marker(sha=OLD)], TRUSTED)[0])

    def test_the_second_marker_can_be_the_one_that_matches(self):
        other = "1" * 40
        git = FakeGit({(OLD, HEAD)}, {OLD: "p1", HEAD: "p1", other: "p9"})
        self.assertTrue(self.decide(git, [marker(sha=other), marker(sha=OLD)])[0])

    def test_marker_shas_come_only_from_trusted_marker_comments(self):
        body = "quoted <!-- code-review: done --> head " + OLD
        comments = [marker(sha=OLD), marker(sha="2" * 40, association="NONE"), {"author_association": "OWNER", "body": body}]
        self.assertEqual(gate.marked_shas(comments, TRUSTED), [OLD])


class RealGitTests(unittest.TestCase):
    """The git side against a real repository: main is merged into a feature branch."""

    def setUp(self):
        import subprocess
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.sh = lambda *a: subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a],
            cwd=self.dir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.sh("init", "-q", "-b", "main")
        self.write("a.txt", "one\ntwo\nthree\n")
        self.sh("add", "-A")
        self.sh("commit", "-q", "-m", "base")
        self.sh("checkout", "-q", "-b", "feat")
        self.write("b.txt", "feature\n")
        self.sh("add", "-A")
        self.sh("commit", "-q", "-m", "feature")
        self.reviewed = self.sh("rev-parse", "HEAD")
        self.sh("checkout", "-q", "main")
        self.write("a.txt", "one\ntwo\nthree\nfour\n")
        self.sh("commit", "-q", "-am", "main moves")
        self.sh("checkout", "-q", "feat")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        with open(f"{self.dir}/{name}", "w") as handle:
            handle.write(text)

    def repo(self):
        return gate.GitRepo(self.dir, "main")

    def test_merging_the_base_keeps_the_change(self):
        self.sh("merge", "-q", "--no-edit", "main")
        head = self.sh("rev-parse", "HEAD")
        git = self.repo()
        self.assertTrue(git.is_ancestor(self.reviewed, head))
        self.assertEqual(git.change_id(self.reviewed), git.change_id(head))
        self.assertTrue(gate.decide(pr(head={"sha": head, "ref": "f"}), [marker(sha=self.reviewed)], TRUSTED, git)[0])

    def test_a_further_edit_changes_the_change(self):
        self.sh("merge", "-q", "--no-edit", "main")
        self.write("b.txt", "feature\nmore\n")
        self.sh("commit", "-q", "-am", "edit")
        head = self.sh("rev-parse", "HEAD")
        git = self.repo()
        self.assertNotEqual(git.change_id(self.reviewed), git.change_id(head))
        self.assertFalse(gate.decide(pr(head={"sha": head, "ref": "f"}), [marker(sha=self.reviewed)], TRUSTED, git)[0])

    def test_an_edit_made_inside_the_merge_changes_the_change(self):
        self.sh("merge", "-q", "--no-edit", "--no-commit", "main")
        self.write("b.txt", "feature\nsneaked in during the merge\n")
        self.sh("add", "-A")
        self.sh("commit", "-q", "-m", "merge main")
        head = self.sh("rev-parse", "HEAD")
        git = self.repo()
        self.assertNotEqual(git.change_id(self.reviewed), git.change_id(head))

    def test_a_commit_that_is_not_in_the_history_is_an_error(self):
        with self.assertRaises(gate.GitError):
            self.repo().change_id("f" * 40)


class ShouldRerunTests(unittest.TestCase):
    def comment_event(self, body="<!-- code-review: done --> head x", association="OWNER", is_pr=True):
        issue = {"number": 7}
        if is_pr:
            issue["pull_request"] = {"url": "u"}
        return {"issue": issue, "comment": {"body": body, "author_association": association}}

    def test_a_trusted_marker_on_a_pull_request_triggers(self):
        self.assertEqual(gate.rerun_target(self.comment_event(), TRUSTED), 7)

    def test_other_comments_do_not(self):
        self.assertIsNone(gate.rerun_target(self.comment_event(body="looks good"), TRUSTED))
        self.assertIsNone(gate.rerun_target(self.comment_event(association="NONE"), TRUSTED))
        self.assertIsNone(gate.rerun_target(self.comment_event(is_pr=False), TRUSTED))


class WorkflowFileTests(unittest.TestCase):
    def test_the_file_name_comes_from_the_workflow_ref(self):
        ref = "owner/repo/.github/workflows/code-review.yml@refs/heads/main"
        self.assertEqual(gate.workflow_file(ref), "code-review.yml")

    def test_an_unexpected_ref_gives_none(self):
        self.assertIsNone(gate.workflow_file("nonsense"))


class PickRunTests(unittest.TestCase):
    def test_the_newest_run_for_the_head_is_picked(self):
        runs = [{"id": 1, "created_at": "2026-01-01T00:00:00Z"}, {"id": 2, "created_at": "2026-01-02T00:00:00Z"}]
        self.assertEqual(gate.pick_run(runs)["id"], 2)

    def test_no_runs_gives_none(self):
        self.assertIsNone(gate.pick_run([]))



PIN = r"^\s*GIT_TAG\s+(dsp|ui)-v[0-9]+\.[0-9]+\.[0-9]+\s*$"
PIN_FILES = r"^CMakeLists\.txt$"


def file(patch, name="CMakeLists.txt", status="modified"):
    item = {"filename": name, "status": status}
    if patch is not None:
        item["patch"] = patch
    return item


PIN_PATCH = (
    "@@ -47,7 +47,7 @@ FetchContent_Declare(\n"
    "     GIT_REPOSITORY https://example.test/shared.git\n"
    "-    GIT_TAG dsp-v0.8.1\n"
    "+    GIT_TAG dsp-v0.8.2\n"
    "     GIT_SHALLOW TRUE\n"
)


class PinOnlyTests(unittest.TestCase):
    def test_a_pure_pin_change_passes(self):
        self.assertTrue(gate.pin_only([file(PIN_PATCH)], PIN, PIN_FILES))

    def test_two_pins_in_one_file_pass(self):
        patch = PIN_PATCH + "@@ -60 +60 @@\n-  GIT_TAG ui-v0.8.0\n+  GIT_TAG ui-v0.9.0\n"
        self.assertTrue(gate.pin_only([file(patch)], PIN, PIN_FILES))

    def test_one_other_added_line_fails(self):
        self.assertFalse(gate.pin_only([file(PIN_PATCH + "+    add_definitions(-DX)\n")], PIN, PIN_FILES))

    def test_one_other_removed_line_fails(self):
        self.assertFalse(gate.pin_only([file(PIN_PATCH + "-    add_definitions(-DX)\n")], PIN, PIN_FILES))

    def test_a_non_cwa_tag_fails(self):
        patch = "@@ -1 +1 @@\n-    GIT_TAG 8.0.8\n+    GIT_TAG 8.0.9\n"
        self.assertFalse(gate.pin_only([file(patch)], PIN, PIN_FILES))

    def test_a_pin_line_in_another_file_fails(self):
        self.assertFalse(gate.pin_only([file(PIN_PATCH, name="src/main.cpp")], PIN, PIN_FILES))

    def test_a_second_file_fails_even_when_the_first_is_a_pin(self):
        self.assertFalse(gate.pin_only([file(PIN_PATCH), file("@@ -1 +1 @@\n-a\n+b\n", name="x.md")], PIN, PIN_FILES))

    def test_added_removed_renamed_files_fail(self):
        for status in ("added", "removed", "renamed"):
            with self.subTest(status=status):
                self.assertFalse(gate.pin_only([file(PIN_PATCH, status=status)], PIN, PIN_FILES))

    def test_a_missing_patch_fails_closed(self):
        self.assertFalse(gate.pin_only([file(None)], PIN, PIN_FILES))

    def test_a_pin_that_is_only_added_or_only_removed_fails(self):
        self.assertFalse(gate.pin_only([file("@@ -1 +1,2 @@\n+  GIT_TAG dsp-v1.0.0\n")], PIN, PIN_FILES))
        self.assertFalse(gate.pin_only([file("@@ -1,2 +1 @@\n-  GIT_TAG dsp-v1.0.0\n")], PIN, PIN_FILES))

    def test_an_empty_diff_fails(self):
        self.assertFalse(gate.pin_only([], PIN, PIN_FILES))
        self.assertFalse(gate.pin_only([file("")], PIN, PIN_FILES))

    def test_without_a_pattern_it_is_off(self):
        self.assertFalse(gate.pin_only([file(PIN_PATCH)], "", PIN_FILES))
        self.assertFalse(gate.pin_only([file(PIN_PATCH)], PIN, ""))

    def test_a_bad_pattern_fails_closed(self):
        self.assertFalse(gate.pin_only([file(PIN_PATCH)], "(", PIN_FILES))


class DecidePinTests(unittest.TestCase):
    def test_a_pin_only_pull_request_passes_without_a_marker(self):
        ok, reason = gate.decide(pr(), [], TRUSTED, files=[file(PIN_PATCH)], pin=(PIN, PIN_FILES))
        self.assertTrue(ok, reason)
        self.assertIn("pin", reason)

    def test_a_pin_plus_another_line_fails_without_a_marker(self):
        ok, _ = gate.decide(pr(), [], TRUSTED, files=[file(PIN_PATCH + "+x\n")], pin=(PIN, PIN_FILES))
        self.assertFalse(ok)

    def test_a_pin_plus_another_line_passes_with_a_marker(self):
        ok, _ = gate.decide(pr(), [marker()], TRUSTED, files=[file(PIN_PATCH + "+x\n")], pin=(PIN, PIN_FILES))
        self.assertTrue(ok)

    def test_an_untrusted_author_cannot_use_the_pin_rule(self):
        for assoc in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"):
            with self.subTest(assoc=assoc):
                ok, _ = gate.decide(pr(author_association=assoc), [], TRUSTED, files=[file(PIN_PATCH)], pin=(PIN, PIN_FILES))
                self.assertFalse(ok)

    def test_a_trusted_author_can(self):
        ok, _ = gate.decide(pr(author_association="MEMBER"), [], TRUSTED, files=[file(PIN_PATCH)], pin=(PIN, PIN_FILES))
        self.assertTrue(ok)

    def test_an_incomplete_file_list_fails_closed(self):
        ok, _ = gate.decide(pr(changed_files=3001), [], TRUSTED, files=[file(PIN_PATCH)], pin=(PIN, PIN_FILES))
        self.assertFalse(ok)

    def test_pin_is_off_when_not_configured(self):
        ok, _ = gate.decide(pr(), [], TRUSTED, files=[file(PIN_PATCH)])
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
