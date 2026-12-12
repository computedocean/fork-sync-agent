"""Offline tests for sync_forks.py. The GitHub API is replaced by a fake; no network, no token."""
import importlib
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLEAN_ENV = {"GH_TOKEN": "test-token", "DRY_RUN": "false", "EXCLUDE": "", "REPORT_REPO": "me/fork-sync-agent",
             "VERIFY_TRIES": "2", "VERIFY_DELAY": "0"}


def load_module(extra_env=None):
    """Import a fresh copy of sync_forks under an isolated environment."""
    env = {k: v for k, v in os.environ.items()
           if k not in {"GH_TOKEN", "DRY_RUN", "EXCLUDE", "REPORT_REPO", "VERIFY_TRIES", "VERIFY_DELAY",
                        "GITHUB_STEP_SUMMARY"}}
    env.update(CLEAN_ENV)
    env.update(extra_env or {})
    with mock.patch.dict(os.environ, env, clear=True):
        sys.path.insert(0, ROOT)
        try:
            sys.modules.pop("sync_forks", None)
            return importlib.import_module("sync_forks")
        finally:
            sys.path.remove(ROOT)


def fork(name, branch="main"):
    return {"name": name, "full_name": f"me/{name}", "fork": True, "archived": False,
            "default_branch": branch, "owner": {"login": "me"}}


class FakeGitHub:
    """Scriptable stand-in for sync_forks.api.

    compare: name -> list of (status, ahead_by) returned in order (last one repeats),
             or name -> {upstream branch: that list}
    upstream_branches: name -> branch names that exist upstream (besides its default)
    renamed: name -> {old upstream branch name: its new name}; GitHub answers a lookup of
             the old name with the renamed branch instead of a 404
    merge:   name -> (status, body)
    parent_branch: name -> upstream default branch
    """

    def __init__(self, forks, compare, merge, parent_branch=None, issues=None, upstream_branches=None,
                 renamed=None):
        self.forks, self.compare, self.merge = forks, compare, merge
        self.parent_branch = parent_branch or {}
        self.upstream_branches = upstream_branches or {}
        self.renamed = renamed or {}
        self.issues = issues or []
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.startswith("/user/repos"):
            return 200, self.forks, {}
        if method == "GET" and path.startswith("/repos/me/") and path.count("/") == 3:
            name = path.split("/")[3]
            if name in self.parent_branch or name in self.compare:
                return 200, {"parent": {"full_name": f"up/{name}",
                                        "default_branch": self.parent_branch.get(name, "main")}}, {}
            return 200, {}, {}
        if "/branches/" in path:
            name, branch = path.split("/")[3], path.split("/branches/")[1]
            if branch in self.renamed.get(name, {}):
                return 200, {"name": self.renamed[name][branch]}, {}
            if branch in self.upstream_branches.get(name, ()):
                return 200, {"name": branch}, {}
            return 404, {}, {}
        if "/compare/" in path:
            name = path.split("/")[3]
            seq = self.compare[name]
            if isinstance(seq, dict):
                seq = seq[path.split("...")[1]]
            status, ahead = seq.pop(0) if len(seq) > 1 else seq[0]
            return (status, {"ahead_by": ahead}, {}) if status == 200 else (status, {"message": "boom"}, {})
        if path.endswith("/merge-upstream"):
            return self.merge[path.split("/")[3]] + ({},)
        if path.startswith("/repos/me/fork-sync-agent/issues"):
            if method == "GET":
                return 200, self.issues, {}
            return 201, {}, {}
        raise AssertionError(f"unexpected call {method} {path}")


def run(gh, extra_env=None):
    mod = load_module(extra_env)
    out = io.StringIO()
    with mock.patch.object(mod, "api", gh), mock.patch.object(mod.time, "sleep", lambda s: None), \
            redirect_stdout(out):
        mod.main()
    return out.getvalue()


def issue_body(gh):
    posts = [b for m, p, b in gh.calls if m in ("POST", "PATCH") and "/issues" in p]
    return posts[-1] if posts else None


class SyncForksTests(unittest.TestCase):
    def test_clean_fast_forward_is_synced_and_closes_nothing(self):
        gh = FakeGitHub([fork("ok")], {"ok": [(200, 4), (200, 0)]},
                        {"ok": (200, {"merge_type": "fast-forward"})})
        out = run(gh)
        self.assertIn("| me/ok | synced | 4 commits behind, fast-forward, verified |", out)
        self.assertIsNone(issue_body(gh))

    def test_still_behind_after_sync_needs_attention(self):  # utopia, gloomberb
        gh = FakeGitHub([fork("utopia")], {"utopia": [(200, 5)]},
                        {"utopia": (200, {"merge_type": "fast-forward", "base_branch": "up:main"})})
        out = run(gh)
        self.assertIn("needs attention", out)
        self.assertIn("still 5 behind", issue_body(gh)["body"])

    def test_compare_lag_recovers_on_retry(self):  # zerotrustassessment-style transient
        gh = FakeGitHub([fork("lag")], {"lag": [(200, 2), (200, 2), (200, 0)]},
                        {"lag": (200, {"merge_type": "fast-forward"})})
        out = run(gh)
        self.assertIn("| me/lag | synced |", out)
        self.assertIsNone(issue_body(gh))

    def test_unknown_count_and_nothing_to_merge_is_up_to_date(self):  # sql-injection-payload-list
        gh = FakeGitHub([fork("sqli")], {"sqli": [(404, None)]},
                        {"sqli": (200, {"merge_type": "none"})})
        out = run(gh)
        self.assertIn("| me/sqli | up to date |", out)
        self.assertNotIn("needs attention", out)

    def test_verify_compare_failure_needs_attention(self):  # entra-docs "still None behind"
        gh = FakeGitHub([fork("docs")], {"docs": [(200, 47), (500, None)]},
                        {"docs": (200, {"merge_type": "fast-forward"})})
        run(gh)
        self.assertIn("could not verify", issue_body(gh)["body"])

    def test_compares_against_same_named_upstream_branch(self):  # utopia: fork 'dev', upstream default 'main'
        gh = FakeGitHub([fork("utopia", branch="dev")], {"utopia": {"dev": [(200, 0)], "main": [(200, 5)]}},
                        {}, parent_branch={"utopia": "main"}, upstream_branches={"utopia": {"dev"}})
        out = run(gh)
        self.assertIn("up to date: **1**", out)
        self.assertNotIn("needs attention", out)
        self.assertFalse(any(p.endswith("merge-upstream") for _, p, _ in gh.calls))

    def test_falls_back_to_upstream_default_when_branch_missing(self):
        gh = FakeGitHub([fork("old", branch="master")], {"old": {"main": [(200, 5)]}},
                        {"old": (200, {"merge_type": "none"})}, parent_branch={"old": "main"})
        run(gh)
        self.assertIn("upstream has no 'master' branch, compared against its default 'main'",
                      issue_body(gh)["body"])

    def test_renamed_upstream_branch_is_not_mistaken_for_a_match(self):  # suna: upstream renamed main -> dev
        gh = FakeGitHub([fork("suna", branch="main")], {"suna": {"dev": [(200, 0)], "main": [(404, None)]}},
                        {}, parent_branch={"suna": "dev"}, renamed={"suna": {"main": "dev"}})
        out = run(gh)
        self.assertIn("up to date: **1**", out)
        self.assertNotIn("needs attention", out)
        self.assertFalse(any(p.endswith("merge-upstream") for _, p, _ in gh.calls))

    def test_conflict_needs_attention(self):
        gh = FakeGitHub([fork("c")], {"c": [(200, 3)]}, {"c": (409, {"message": "merge conflict"})})
        run(gh)
        self.assertIn("merge conflict", issue_body(gh)["body"])

    def test_dry_run_never_merges_or_files_issue(self):
        gh = FakeGitHub([fork("d")], {"d": [(200, 3)]}, {})
        out = run(gh, {"DRY_RUN": "true"})
        self.assertIn("would sync", out)
        self.assertFalse(any(p.endswith("merge-upstream") or "/issues" in p for _, p, _ in gh.calls))


if __name__ == "__main__":
    unittest.main()
