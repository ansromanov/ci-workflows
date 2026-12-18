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


if __name__ == "__main__":
    unittest.main()
