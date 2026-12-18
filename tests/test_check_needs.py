"""Tests for scripts/check_needs.py, the fail-closed check behind the `CI passed` job."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("check_needs", Path(__file__).parent.parent / "scripts" / "check_needs.py")
check_needs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_needs)


def needs(**results):
    return {name: {"result": result} for name, result in results.items()}


class BadJobsTests(unittest.TestCase):
    def test_all_green_passes(self):
        self.assertEqual(check_needs.bad_jobs(needs(a="success", b="success")), [])

    def test_a_failure_or_cancellation_fails(self):
        self.assertEqual(check_needs.bad_jobs(needs(a="success", b="failure")), ["b"])
        self.assertEqual(check_needs.bad_jobs(needs(a="cancelled")), ["a"])

    def test_an_unknown_or_missing_result_fails(self):
        self.assertEqual(check_needs.bad_jobs({"a": {}, "b": {"result": "weird"}}), ["a", "b"])

    def test_skipped_fails_unless_listed(self):
        n = needs(a="success", pr_only="skipped", other="skipped")
        self.assertEqual(check_needs.bad_jobs(n, allow_skipped=("pr_only",), event="push"), ["other"])

    def test_on_a_pull_request_only_the_pr_list_applies(self):
        n = needs(a="success", pr_only="skipped", docker="skipped")
        bad = check_needs.bad_jobs(n, allow_skipped=("pr_only",), allow_skipped_pr=("docker",), event="pull_request")
        self.assertEqual(bad, ["pr_only"])

    def test_the_pr_list_does_not_apply_to_other_events(self):
        n = needs(a="success", docker="skipped")
        self.assertEqual(check_needs.bad_jobs(n, allow_skipped_pr=("docker",), event="push"), ["docker"])

    def test_nothing_is_skippable_on_a_pull_request_by_default(self):
        n = needs(a="success", pr_only="skipped")
        self.assertEqual(check_needs.bad_jobs(n, allow_skipped=("pr_only",), event="pull_request"), ["pr_only"])

    def test_pull_request_target_counts_as_a_pull_request(self):
        n = needs(a="success", pr_only="skipped")
        self.assertEqual(check_needs.bad_jobs(n, allow_skipped=("pr_only",), event="pull_request_target"), ["pr_only"])

    def test_no_needed_jobs_fails(self):
        self.assertNotEqual(check_needs.bad_jobs({}), [])


class MainTests(unittest.TestCase):
    def run_main(self, env):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, env, clear=True):
            return check_needs.main()

    def test_green_run_exits_zero(self):
        self.assertEqual(self.run_main({"NEEDS": '{"a": {"result": "success"}}'}), 0)

    def test_red_run_exits_one(self):
        self.assertEqual(self.run_main({"NEEDS": '{"a": {"result": "failure"}}'}), 1)

    def test_bad_input_exits_one(self):
        self.assertEqual(self.run_main({"NEEDS": "not json"}), 1)
        self.assertEqual(self.run_main({"NEEDS": "[]"}), 1)
        self.assertEqual(self.run_main({}), 1)

    def test_lists_are_read_from_the_environment(self):
        env = {
            "NEEDS": '{"a": {"result": "success"}, "b": {"result": "skipped"}}',
            "EVENT_NAME": "pull_request",
            "ALLOW_SKIPPED": "",
            "ALLOW_SKIPPED_PR": " b , ",
        }
        self.assertEqual(self.run_main(env), 0)


if __name__ == "__main__":
    unittest.main()
