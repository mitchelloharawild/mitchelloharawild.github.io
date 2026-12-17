"""Tests for scripts/report.py (no network: `gh` is replaced by a fake, git
runs against a local bare repo)."""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import report  # noqa: E402
from hubconfig import load_config  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "report"
QUARTO = (ROOT / "tests" / "fixtures" / "report" / "_quarto.yml").read_text(encoding="utf-8")  # a frozen copy
REPO = "mitchelloharawild/mitchelloharawild.github.io"


def outcome():
    return json.loads((FIX / "outcome.json").read_text(encoding="utf-8"))


class FakeGitHub:
    """Answers the REST calls report.py makes; records writes."""

    def __init__(self, issues=(), prs=(), labels=("site",)):
        self.issues = [dict(i) for i in issues]
        self.prs = [dict(p) for p in prs]
        self.labels = set(labels)
        self.writes = []
        self.next = 100

    def __call__(self, method, path, data=None, paginate=False):
        if method != "GET":
            self.writes.append((method, path, data))
        if method == "GET" and "/issues?" in path:
            return [[i for i in self.issues if i.get("state", "open") == "open"]]
        if method == "GET" and "/labels/" in path:
            name = path.rsplit("/", 1)[1]
            if name not in self.labels:
                raise report.GhError(["api"], 1, "gh: Not Found (HTTP 404)")
            return {"name": name}
        if method == "POST" and path.endswith("/labels"):
            self.labels.add(data["name"])
            return data
        if method == "GET" and "/pulls?" in path:
            return sorted(self.prs, key=lambda p: -p["number"])[:1]
        if method == "POST" and path.endswith("/issues"):
            self.next += 1
            return {"number": self.next}
        if method == "POST" and path.endswith("/pulls"):
            self.next += 1
            return {"number": self.next}
        return {}

    def calls(self, method, fragment):
        return [w for w in self.writes if w[0] == method and fragment in w[1]]


def reporter(gh, out=None, dry_run=False, **kw):
    return report.Reporter(REPO, out or outcome(), dry_run=dry_run, api=gh,
                           log=lambda m: None, **kw)


def issue(number, kind, key, body="old", title="t"):
    return {"number": number, "state": "open", "title": title,
            "body": f"{body}\n\n<!-- hub-issue: {kind} {key} -->"}


class TestIssues(unittest.TestCase):
    def test_open_update_close(self):
        out = outcome()
        same = report.problem_body(out["problems"][0])
        gh = FakeGitHub(issues=[
            {"number": 1, "state": "open", "title": out["problems"][0]["title"], "body": same},
            issue(2, "site-failing", "mitchelloharawild/vitae"),       # gone: close
            issue(3, "duplicate-name", "fable"),                        # gone: close
            {"number": 4, "state": "open", "title": "pr", "body": "<!-- hub-issue: site-failing x/y -->",
             "pull_request": {}},                                       # a PR: ignored
            {"number": 5, "state": "open", "title": "unrelated", "body": "hello"},
        ])
        r = reporter(gh)
        r.sync_issues()
        # #1 matches exactly: untouched
        self.assertEqual(gh.calls("PATCH", "/issues/1"), [])
        # ggtime failing: new issue with label `site` (exists), marker at the end
        created = gh.calls("POST", f"repos/{REPO}/issues")
        created = [c for c in created if c[1].endswith("/issues")]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][2]["labels"], ["site"])
        self.assertTrue(created[0][2]["body"].endswith(
            "<!-- hub-issue: site-failing mitchelloharawild/ggtime -->"))
        # #2 and #3 closed with a comment
        for n in (2, 3):
            self.assertEqual(len(gh.calls("POST", f"/issues/{n}/comments")), 1)
            self.assertEqual(gh.calls("PATCH", f"/issues/{n}")[0][2]["state"], "closed")
        self.assertIn("answers again", gh.calls("POST", "/issues/2/comments")[0][2]["body"])
        for n in (4, 5):
            self.assertEqual([w for w in gh.writes if f"/{n}" in w[1]], [])

    def test_update_when_body_changed_and_label_created(self):
        out = outcome()
        out["problems"] = [out["problems"][0]]
        out["problems"][0]["body"] = "new text"
        gh = FakeGitHub(issues=[issue(7, "not-a-package", "mitchelloharawild/talk")], labels=())
        reporter(gh, out).sync_issues()
        patch = gh.calls("PATCH", "/issues/7")
        self.assertEqual(len(patch), 1)
        self.assertTrue(patch[0][2]["body"].startswith("new text"))
        self.assertEqual(gh.labels, set())   # nothing created: no new issue

        out["problems"].append({"kind": "duplicate-name", "key": "fable",
                                "title": "two fables", "body": "b"})
        gh = FakeGitHub(labels=())
        reporter(gh, out).sync_issues()
        self.assertEqual(gh.labels, {"package"})

    def test_duplicates_closed(self):
        out = outcome()
        out["problems"] = [out["problems"][0]]
        gh = FakeGitHub(issues=[issue(1, "not-a-package", "mitchelloharawild/talk"),
                                issue(2, "not-a-package", "mitchelloharawild/talk")])
        reporter(gh, out).sync_issues()
        self.assertEqual(gh.calls("PATCH", "/issues/2")[-1][2]["state"], "closed")
        self.assertNotIn("closed", json.dumps(gh.calls("PATCH", "/issues/1")))

    def test_dry_run_writes_nothing(self):
        gh = FakeGitHub(issues=[issue(2, "site-failing", "mitchelloharawild/vitae")], labels=())
        r = reporter(gh, dry_run=True)
        r.sync_issues()
        self.assertEqual(gh.writes, [])
        kinds = sorted(k for k, _ in r.actions)
        self.assertEqual(kinds, ["close", "create", "create"])

    def test_dry_run_survives_unreadable_issues(self):
        def broken(*a, **k):
            raise report.GhError(["api"], 1, "HTTP 401")
        r = reporter(broken, dry_run=True)
        r.sync_issues()
        self.assertTrue(any(k == "note" for k, _ in r.actions))


class TestProposalRule(unittest.TestCase):
    def test_edits_sorted_and_hash_stable(self):
        p = outcome()["proposal"]
        edits = report.proposal_edits(p)
        self.assertEqual([e["op"] for e in edits], ["rename", "add", "redirect"])
        p2 = json.loads(json.dumps(p))
        p2["new"] = list(reversed(p2["new"]))
        self.assertEqual(report.proposal_hash(report.proposal_edits(p2)), report.proposal_hash(edits))
        self.assertEqual(len(report.proposal_hash(edits)), 64)
        self.assertEqual(report.proposal_edits({}), [])
        self.assertEqual(report.proposal_edits({"new": [], "moves": [
            {"old_key": "a", "new_key": "org/a", "redirect": None}]}),
            [{"op": "rename", "from": "a", "to": "org/a"}])

    def test_decide(self):
        edits = [{"op": "add", "key": "x"}]
        h = report.proposal_hash(edits)
        self.assertEqual(report.decide(edits, None), "push")
        self.assertEqual(report.decide(edits, {"state": "open", "hash": h}), "none")
        self.assertEqual(report.decide(edits, {"state": "closed", "merged": False, "hash": h}), "none")
        self.assertEqual(report.decide(edits, {"state": "closed", "merged": True, "hash": h}), "push")
        self.assertEqual(report.decide(edits, {"state": "open", "hash": "0" * 64}), "push")
        self.assertEqual(report.decide(edits, {"state": "closed", "hash": "0" * 64}), "push")
        self.assertEqual(report.decide([], {"state": "open", "hash": h}), "close")
        self.assertEqual(report.decide([], {"state": "closed", "hash": h}), "none")
        self.assertEqual(report.decide([], None), "none")

    def pr(self, number, state, edits=None, merged=False):
        h = report.proposal_hash(edits if edits is not None else
                                 report.proposal_edits(outcome()["proposal"]))
        return {"number": number, "state": state, "merged_at": "2026" if merged else None,
                "body": f"x\n<!-- hub:proposal {h} -->"}

    def run_sync(self, gh, out=None, pushed=True):
        r = reporter(gh, out)
        with mock.patch.object(report.Reporter, "build_branch", return_value=pushed) as b:
            r.sync_proposal()
        return r, b

    def test_same_proposal_does_nothing(self):
        for state in ("open", "closed"):
            gh = FakeGitHub(prs=[self.pr(5, state)])
            r, b = self.run_sync(gh)
            b.assert_not_called()
            self.assertEqual(gh.writes, [])
            self.assertIn("unchanged since #5", r.proposal_status)

    def test_changed_proposal_updates_open_pr(self):
        gh = FakeGitHub(prs=[self.pr(5, "open", edits=[{"op": "add", "key": "old"}])])
        r, b = self.run_sync(gh)
        b.assert_called_once()
        patch = gh.calls("PATCH", "/pulls/5")
        self.assertEqual(len(patch), 1)
        h = report.proposal_hash(report.proposal_edits(outcome()["proposal"]))
        self.assertIn(f"<!-- hub:proposal {h} -->", patch[0][2]["body"])
        self.assertEqual(gh.calls("POST", "/pulls"), [])

    def test_changed_proposal_opens_new_pr_after_closed(self):
        gh = FakeGitHub(prs=[self.pr(5, "closed", edits=[{"op": "add", "key": "old"}])])
        r, b = self.run_sync(gh)
        post = gh.calls("POST", "/pulls")
        self.assertEqual(post[0][2]["head"], "hub/proposals")
        self.assertEqual(post[0][2]["base"], "main")
        self.assertEqual(post[0][2]["title"], "hub: proposed changes")
        self.assertEqual(r.proposal_status, "opened #101")

    def test_empty_proposal_closes_open_pr(self):
        out = outcome()
        out["proposal"] = {"new": [], "moves": []}
        gh = FakeGitHub(prs=[self.pr(5, "open")])
        r, b = self.run_sync(gh, out)
        b.assert_not_called()
        self.assertEqual(gh.calls("PATCH", "/pulls/5")[0][2], {"state": "closed"})

    def test_nothing_pushed_when_main_has_edits(self):
        gh = FakeGitHub()
        r, b = self.run_sync(gh, pushed=False)
        self.assertEqual(gh.writes, [])
        self.assertIn("already has", r.proposal_status)

    def test_edit_failure_reported(self):
        gh = FakeGitHub()
        r = reporter(gh)
        with mock.patch.object(report.Reporter, "build_branch",
                               side_effect=report.EditError("bad layout")):
            r.sync_proposal()
        self.assertEqual(gh.writes, [])
        self.assertEqual(r.proposal_failed[0], "bad layout")
        text = report.summary(r.outcome, r, False)
        self.assertIn("Make these by hand", text)
        self.assertIn("1. rename `hextile:` to `hextiles:`", text)

    def test_pr_body_preview(self):
        out = outcome()
        body = report.pr_body(out, report.proposal_edits(out["proposal"]))
        self.assertIn("### grafts", body)
        self.assertIn("not on CRAN, development 0.0.1", body)
        self.assertIn("[https://pkg.mitchelloharawild.com/grafts/](https://pkg.mitchelloharawild.com/grafts/), answered", body)
        self.assertIn('<img src="https://raw.githubusercontent.com/', body)
        self.assertIn("**none**: none of its GitHub topics", body)
        self.assertIn("`hextile` → `hextiles`", body)
        self.assertIn("`hextile: /hextiles/`", body)
        self.assertNotIn("<script>", body)
        self.assertNotIn("](javascript", body)
        self.assertIn("  - No `BugReports` \\[x\\]", body)
        self.assertNotIn("@someone", body)
        self.assertTrue(body.rstrip().endswith("-->"))


def packages_block(text):
    lines = text.split("\n")
    start = lines.index("  packages:")
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("  ") and not lines[i].startswith("    "))
    return lines[start:end]


class TestLineEdits(unittest.TestCase):
    def comments(self, text):
        return [l.strip() for l in text.split("\n") if l.strip().startswith("#") or " # " in l]

    def test_add_key_after_last_entry(self):
        new = report.edit_config_text(QUARTO, [{"op": "add", "key": "grafts"},
                                              {"op": "add", "key": "org/thing"}])
        block = packages_block(new)
        tail = [l for l in block if l.strip()][-4:]
        self.assertEqual(tail, ["    startr-academy/qlcheckr:", "      listed: false",
                                "    grafts:", "    org/thing:"])
        self.assertEqual(self.comments(new), self.comments(QUARTO))
        cfg = yaml.safe_load(new)["hub"]["packages"]
        self.assertIsNone(cfg["grafts"])
        self.assertEqual(report.unified_diff(QUARTO, new).count("\n+    "), 2)

    def test_rename_key_keeps_settings(self):
        new = report.edit_config_text(QUARTO, [{"op": "rename", "from": "hexmap", "to": "org/hexmap"}])
        self.assertIn("    org/hexmap:\n      group: graphics\n      lifecycle: superseded", new)
        self.assertNotIn("\n    hexmap:", new)
        self.assertEqual(len(new.split("\n")), len(QUARTO.split("\n")))
        # order kept
        keys = list(yaml.safe_load(new)["hub"]["packages"])
        old = list(yaml.safe_load(QUARTO)["hub"]["packages"])
        self.assertEqual(keys, [("org/hexmap" if k == "hexmap" else k) for k in old])

    def test_redirect_into_empty_flow_mapping(self):
        self.assertIn("  redirects: {}   ", QUARTO)
        new = report.edit_config_text(QUARTO, [{"op": "redirect", "from": "ggfoo", "to": "/ggbar/"}])
        self.assertIn("  redirects:                  # old path: new URL (absolute or root-relative)\n"
                      "    ggfoo: /ggbar/", new)
        self.assertEqual(yaml.safe_load(new)["hub"]["redirects"], {"ggfoo": "/ggbar/"})

    def test_redirect_into_block(self):
        text = re.sub(r"(?m)^  redirects: \{\}.*$",
                      "  redirects:\n    old1: /new1/\n    # keep me\n    old2: https://example.org/x/", QUARTO)
        new = report.edit_config_text(text, [{"op": "redirect", "from": "ggfoo", "to": "/ggbar/"},
                                             {"op": "redirect", "from": "z", "to": "https://a.b/c d"}])
        self.assertTrue(new.rstrip("\n").endswith(
            "    old2: https://example.org/x/\n    ggfoo: /ggbar/\n    z: \"https://a.b/c d\""))
        self.assertIn("    # keep me", new)
        self.assertEqual(list(yaml.safe_load(new)["hub"]["redirects"]), ["old1", "old2", "ggfoo", "z"])

    def test_redirect_block_created(self):
        text = QUARTO.replace("  redirects: {}               # old path: new URL (absolute or root-relative)\n", "")
        self.assertNotIn("redirects", text)
        new = report.edit_config_text(text, [{"op": "redirect", "from": "a", "to": "/b/"}])
        self.assertIn("      listed: false\n  redirects:\n    a: /b/", new)

    def test_all_edits_together_load(self):
        edits = report.proposal_edits(outcome()["proposal"])
        new = report.edit_config_text(QUARTO, edits)
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "_quarto.yml").write_text(new)
            cfg = load_config(tmp / "_quarto.yml")
        finally:
            shutil.rmtree(tmp)
        self.assertIn("mitchelloharawild/grafts", cfg.entries)
        self.assertIn("mitchelloharawild/hextiles", cfg.entries)
        self.assertNotIn("mitchelloharawild/hextile", cfg.entries)
        self.assertEqual(cfg.entries["mitchelloharawild/hextiles"].group, "graphics")
        self.assertEqual(cfg.redirects, {"hextile": "/hextiles/"})

    def test_failures(self):
        with self.assertRaisesRegex(report.EditError, "no line `nothere:`|no entry"):
            report.edit_config_text(QUARTO, [{"op": "rename", "from": "nothere", "to": "x"}])
        with self.assertRaisesRegex(report.EditError, "already has an entry"):
            report.edit_config_text(QUARTO, [{"op": "add", "key": "vitae"}])
        inline = QUARTO.replace("  redirects: {}", "  redirects: {a: /b/}")
        with self.assertRaisesRegex(report.EditError, "inline"):
            report.edit_config_text(inline, [{"op": "redirect", "from": "c", "to": "/d/"}])
        quoted = QUARTO.replace("    hextile:\n", '    "hextile":\n')
        with self.assertRaises(report.EditError):
            report.edit_config_text(quoted, [{"op": "rename", "from": "hextile", "to": "hextiles"}])

    def test_verification_failure(self):
        # A line edit that lands in the wrong place is caught by parsing.
        def wrong(text, e):
            return text.replace("  redirects: {}", "  redirects: {}\n  grafts:")
        with mock.patch.object(report, "apply_edit", wrong):
            with self.assertRaisesRegex(report.EditError, "isn't what the edits should give"):
                report.edit_config_text(QUARTO, [{"op": "add", "key": "grafts"}])

    def test_pending_edits(self):
        doc = yaml.safe_load(QUARTO)
        edits = [{"op": "add", "key": "vitae"}, {"op": "add", "key": "mitchelloharawild/icons"},
                 {"op": "add", "key": "grafts"}]
        self.assertEqual(report.pending_edits(doc, edits), [{"op": "add", "key": "grafts"}])


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class TestBuildBranch(unittest.TestCase):
    """build_branch against a local bare 'origin'."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        origin, seed, self.work = self.tmp / "origin.git", self.tmp / "seed", self.tmp / "work"
        git("init", "-q", "--bare", "-b", "main", str(origin), cwd=self.tmp)
        git("init", "-q", "-b", "main", str(seed), cwd=self.tmp)
        (seed / "_quarto.yml").write_text(QUARTO)
        git("add", ".", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed", cwd=seed)
        git("push", "-q", str(origin), "main", cwd=seed)
        git("clone", "-q", str(origin), str(self.work), cwd=self.tmp)
        self.origin = origin

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_branch_reset_and_pushed(self):
        r = reporter(FakeGitHub(), git=report.Git(self.work))
        edits = report.proposal_edits(outcome()["proposal"])
        self.assertTrue(r.build_branch(edits))
        log = git("log", "--format=%an <%ae>|%s", "hub/proposals", cwd=self.origin).splitlines()
        self.assertEqual(log[0], f"{report.BOT_NAME} <{report.BOT_EMAIL}>|hub: proposed changes")
        self.assertEqual(len(log), 2)
        pushed = git("show", "hub/proposals:_quarto.yml", cwd=self.origin)
        self.assertEqual(pushed, report.edit_config_text(QUARTO, edits))
        # rebuilt from main again (force-push), still one commit on top
        self.assertTrue(r.build_branch([{"op": "add", "key": "other"}]))
        self.assertEqual(len(git("log", "--format=%s", "hub/proposals", cwd=self.origin).splitlines()), 2)
        self.assertEqual(git("worktree", "list", cwd=self.work).count("\n"), 1)

    def test_nothing_when_main_has_it(self):
        r = reporter(FakeGitHub(), git=report.Git(self.work))
        self.assertFalse(r.build_branch([{"op": "add", "key": "vitae"}]))
        self.assertEqual(git("branch", "--list", "hub/proposals", cwd=self.origin), "")


class TestSummary(unittest.TestCase):
    def test_escaping_helpers(self):
        self.assertEqual(report.md("a *b* <i>"), "a \\*b\\* &lt;i&gt;")
        self.assertNotIn("[x](", report.md("[x](javascript:alert(1))"))
        self.assertEqual(report.md("@user"), "@\u200buser")
        self.assertEqual(report.code("a`b"), "``a`b``")
        self.assertEqual(report.md_spans("No `BugReports` *x*"), "No `BugReports` \\*x\\*")
        self.assertEqual(report.md_spans("`a` [b](javascript:c)"), "`a` \\[b\\]\\(javascript:c\\)")
        self.assertEqual(report.link("x", "javascript:alert(1)"), "x")
        self.assertEqual(report.link("x", "https://a.b/c"), "[x](https://a.b/c)")
        self.assertEqual(report.link("x", "https://a.b/c) [y](z"), "x")

    def test_order_and_escaping(self):
        out = outcome()
        out["lint"]["evil<b>"] = ["**bold** <img src=x> @team"]
        out["missing"].append({"package": "x_y_", "universe": "u"})
        text = report.summary(out, None, False)
        heads = [l for l in text.splitlines() if l.startswith("### ")]
        self.assertEqual(heads, ["### Added and removed", "### Sites", "### Problems",
                                 "### Proposed changes", "### On r-universe, not listed",
                                 "### Notes", "### Lint"])
        self.assertIn("- Added: ggtime", text)
        self.assertIn("- Removed: oldpkg", text)
        self.assertLess(text.index("ggtime: **failing**"), text.index("vitae: failed once"))
        self.assertIn("evil&lt;b&gt;", text)
        self.assertIn("\\*\\*bold\\*\\* &lt;img src=x&gt; @\u200bteam", text)
        self.assertIn("x\\_y\\_", text)
        self.assertNotIn("<img src=x>", text)

    def test_fatal_and_missing(self):
        self.assertIn("No readable", report.summary(None, None, False))
        text = report.summary({"fatal": "hub: bad ~~~ key"}, None, False)
        self.assertIn("~~~~\nhub: bad ~~~ key\n~~~~", text)


class TestMain(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in ("GITHUB_STEP_SUMMARY", "GITHUB_RUN_ID", "GITHUB_REPOSITORY", "GITHUB_RUN_NUMBER"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()

    def run_main(self, args):
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = report.main(args)
        return rc, buf.getvalue(), err.getvalue()

    def test_bad_repo(self):
        self.assertEqual(self.run_main(["--outcome", "x", "--repo", "bad repo"])[0], 2)

    def test_no_outcome(self):
        rc, out, _ = self.run_main(["--outcome", "/nonexistent.json", "--repo", REPO])
        self.assertEqual(rc, 1)
        self.assertIn("No readable", out)

    def test_fatal(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "o.json").write_text(json.dumps({"fatal": "boom"}))
            with mock.patch.object(report, "gh", side_effect=AssertionError("no gh on fatal")):
                rc, out, _ = self.run_main(["--outcome", str(tmp / "o.json"), "--repo", REPO])
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(rc, 1)
        self.assertIn("boom", out)

    def test_dry_run_without_github(self):
        def no_gh(args, input=None):
            self.assertIn(args[2], ("GET",))
            raise report.GhError(args, 1, "gh: not logged in")
        with mock.patch.object(report, "gh", no_gh):
            rc, out, err = self.run_main(["--outcome", str(FIX / "outcome.json"), "--repo", REPO,
                                          "--config", str(ROOT / "_quarto.yml"), "--dry-run"])
        self.assertEqual(rc, 0, err)
        self.assertIn("would open a pull request", out)
        self.assertIn("+    grafts:", out)
        self.assertIn("would open issue", out)


if __name__ == "__main__":
    unittest.main()
