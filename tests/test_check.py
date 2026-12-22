"""Tests for scripts/check.py (no network: HTTP is replaced by fakes)."""

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check  # noqa: E402
from hubconfig import load_config  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "check"


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class FakeChecker:
    """check_url stand-in: url -> (ok, detail); records calls."""

    def __init__(self, answers=None, default=(True, "HTTP 200")):
        self.answers = answers or {}
        self.default = default
        self.calls = []

    def __call__(self, url, tries=check.TRIES):
        self.calls.append(url)
        return self.answers.get(url, self.default)


class TestCheckUrl(unittest.TestCase):
    def test_ok_first_try(self):
        calls = []

        def status(url, method):
            calls.append(method)
            return 200
        self.assertEqual(check.check_url("https://x/", status=status, sleep=lambda s: None),
                         (True, "HTTP 200"))
        self.assertEqual(calls, ["HEAD"])

    def test_get_when_head_not_allowed(self):
        calls = []

        def status(url, method):
            calls.append(method)
            return 405 if method == "HEAD" else 200
        ok, _ = check.check_url("https://x/", status=status, sleep=lambda s: None)
        self.assertTrue(ok)
        self.assertEqual(calls, ["HEAD", "GET"])

    def test_three_tries_then_fail(self):
        calls = []

        def status(url, method):
            calls.append(method)
            return 404
        self.assertEqual(check.check_url("https://x/", status=status, sleep=lambda s: None),
                         (False, "HTTP 404"))
        self.assertEqual(len(calls), 3)

    def test_network_error_then_success(self):
        answers = iter([OSError("timed out"), 200])

        def status(url, method):
            a = next(answers)
            if isinstance(a, Exception):
                raise a
            return a
        self.assertTrue(check.check_url("https://x/", status=status, sleep=lambda s: None)[0])

    def test_network_error_detail(self):
        def status(url, method):
            raise OSError("boom")
        ok, detail = check.check_url("https://x/", status=status, sleep=lambda s: None)
        self.assertFalse(ok)
        self.assertIn("no answer", detail)


class TestStateMachine(unittest.TestCase):
    def test_transitions(self):
        self.assertEqual(check.next_state(None, True), "ok")
        self.assertEqual(check.next_state(None, False), "failed-once")
        self.assertEqual(check.next_state("ok", False), "failed-once")
        self.assertEqual(check.next_state("failed-once", False), "failing")
        self.assertEqual(check.next_state("failing", False), "failing")
        self.assertEqual(check.next_state("failing", True), "ok")
        self.assertEqual(check.next_state("failed-once", True), "ok")

    def test_check_sites_uses_previous_state(self):
        live = load("live.json")
        listing = load("collected.json")["state"]["listing"]
        fake = FakeChecker(default=(False, "HTTP 404"))
        sites = check.check_sites(listing, live, True, fake)
        self.assertEqual(sites["mitchelloharawild/distributional"]["state"], "failed-once")
        # ggtime was at mitchelloharawild/oldname (failed-once): found by name
        self.assertEqual(sites["mitchelloharawild/ggtime"]["state"], "failing")
        self.assertEqual(sites["mitchelloharawild/ggtime"]["detail"], "HTTP 404")

    def test_no_fetch_keeps_state(self):
        live = load("live.json")
        listing = load("collected.json")["state"]["listing"]
        fake = FakeChecker()
        sites = check.check_sites(listing, live, False, fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(sites["mitchelloharawild/distributional"]["state"], "ok")
        self.assertEqual(sites["mitchelloharawild/ggtime"]["state"], "failed-once")
        sites = check.check_sites(listing, None, False, fake)
        self.assertTrue(all(s["state"] == "ok" for s in sites.values()))


class TestChanged(unittest.TestCase):
    def setUp(self):
        self.state = {
            "hub_commit": "abc", "date": "2026-12-17T00:00:00Z", "run_url": "u1",
            "repos": {"o/a": {"package": {"logo": {"oid": "1"}}, "pushed_at": "x"}},
            "cran": {"a": {"status": "release", "version": "1.0"}},
            "sites": {"o/a": {"state": "ok", "url": "https://a/"}},
            "listing": [{"name": "a", "repo": "o/a"}],
        }

    def test_no_live_is_changed(self):
        self.assertTrue(check.is_changed(self.state, None))
        self.assertTrue(check.is_changed(self.state, {"broken": True}))

    def test_volatile_fields_ignored(self):
        live = copy.deepcopy(self.state)
        live["date"] = "2020-01-01T00:00:00Z"
        live["run_url"] = "u0"
        live["repos"]["o/a"]["pushed_at"] = "y"
        self.assertFalse(check.is_changed(self.state, live))

    def test_each_part_counts(self):
        for mutate in (
            lambda s: s.update(hub_commit="def"),
            lambda s: s["listing"][0].update(title="New"),
            lambda s: s["repos"]["o/a"]["package"]["logo"].update(oid="2"),
            lambda s: s["cran"]["a"].update(version="1.1"),
            lambda s: s["sites"]["o/a"].update(state="failed-once"),
        ):
            live = copy.deepcopy(self.state)
            mutate(live)
            self.assertTrue(check.is_changed(self.state, live))


class TestRobots(unittest.TestCase):
    listing = [{"name": "a", "repo": "o/a", "href": "https://pkg.example/a/"},
               {"name": "b", "repo": "o/b", "href": "https://b.example.org"}]

    def test_only_200_sitemaps(self):
        sites = {"o/a": {"state": "ok"}, "o/b": {"state": "ok"}}
        fake = FakeChecker({"https://b.example.org/sitemap.xml": (False, "HTTP 404")})
        maps = check.package_sitemaps(self.listing, sites, True, None, fake)
        self.assertEqual(maps, ["https://pkg.example/a/sitemap.xml"])
        text = check.robots_txt("https://pkg.example", maps)
        self.assertEqual(text, "User-agent: *\nAllow: /\n\n"
                               "Sitemap: https://pkg.example/sitemap.xml\n"
                               "Sitemap: https://pkg.example/a/sitemap.xml\n")

    def test_failing_site_not_fetched(self):
        sites = {"o/a": {"state": "failed-once"}, "o/b": {"state": "ok"}}
        fake = FakeChecker()
        maps = check.package_sitemaps(self.listing, sites, True, None, fake)
        self.assertEqual(fake.calls, ["https://b.example.org/sitemap.xml"])
        self.assertEqual(maps, ["https://b.example.org/sitemap.xml"])

    def test_no_fetch_keeps_previous_listed_lines(self):
        prev = ("User-agent: *\nSitemap: https://pkg.example/sitemap.xml\n"
                "Sitemap: https://b.example.org/sitemap.xml\n"
                "Sitemap: https://gone.example/sitemap.xml\n")
        fake = FakeChecker()
        maps = check.package_sitemaps(self.listing, {}, False, prev, fake)
        self.assertEqual(maps, ["https://b.example.org/sitemap.xml"])
        self.assertEqual(fake.calls, [])
        self.assertEqual(check.package_sitemaps(self.listing, {}, False, None, fake), [])


class TestLatest(unittest.TestCase):
    @staticmethod
    def package(name, released, **fields):
        return {"name": name, "title": f"Tools & 'things' for {name}", "version": "1.0.0.9000",
                "cran": "1.0.0", "cran-date": released, "href": f"https://pkg.example/{name}/", **fields}

    def test_items(self):
        items = check.latest_items([
            self.package("old", "2025-01-15"), self.package("new", "2026-12-07"),
            {"name": "dev", "title": "Not on CRAN", "version": "0.1.0", "href": "https://pkg.example/dev/"}])
        self.assertEqual([i["title"] for i in items], ["new 1.0.0", "old 1.0.0"])
        self.assertEqual(items[0], {"title": "new 1.0.0", "subtitle": "R package: Tools & 'things' for new",
                                    "date": "2026-12-07", "href": "https://pkg.example/new/"})

    def test_newest_six(self):
        items = check.latest_items([self.package(f"p{m}", f"2026-{m:02}-01") for m in range(1, 10)])
        self.assertEqual([i["date"][5:7] for i in items], ["09", "08", "07", "06", "05", "04"])

    def test_malformed_left_out(self):
        bad = [self.package("a", "2026-1-2"), self.package("b", "20260102"), self.package("c", 2026),
               self.package("d", "2026-01-02", title=""), self.package("e", "2026-01-02", href=None),
               self.package("f", "2026-01-02", href="http://pkg.example/f/")]
        with mock.patch("sys.stderr"):
            items = check.latest_items(bad + [self.package("ok", "2026-01-01")])
        self.assertEqual([i["title"] for i in items], ["ok 1.0.0"])


class TestAssemble(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(ROOT / "_quarto.yml")
        self.collected = load("collected.json")
        self.live = load("live.json")

    def run_assemble(self, fake, fetch=True, live="default"):
        return check.assemble(self.collected, self.live if live == "default" else live,
                              self.cfg, fetch=fetch, checker=fake, commit="c0ffee",
                              url="https://run/1", date="2026-12-17T00:00:00Z")

    def test_outcome(self):
        fake = FakeChecker({
            "https://pkg.mitchelloharawild.com/ggtime/": (False, "HTTP 404"),
            "https://ggtime.example.org/": (False, "HTTP 503"),
            "https://pkg.mitchelloharawild.com/grafts/": (False, "HTTP 404"),
        })
        hub, robots, out = self.run_assemble(fake)
        self.assertIsNone(out["fatal"])
        self.assertTrue(out["changed"])
        self.assertEqual(out["hub_commit"], "c0ffee")
        self.assertEqual(out["run_url"], "https://run/1")
        self.assertEqual(out["added"], ["ggtime"])
        self.assertEqual(out["removed"], ["oldpkg"])
        self.assertEqual(out["missing"], [{"package": "fasster", "universe": "tidyverts"}])
        self.assertEqual(out["notes"], ["Read 3 repos with GraphQL."])
        # ggtime: failed-once (under its old repo) + failure now -> failing -> problem
        self.assertEqual(out["sites"]["mitchelloharawild/ggtime"]["state"], "failing")
        kinds = [(p["kind"], p["key"]) for p in out["problems"]]
        self.assertEqual(kinds, [("not-a-package", "mitchelloharawild/talk"),
                                 ("site-failing", "mitchelloharawild/ggtime")])
        self.assertIn("https://pkg.mitchelloharawild.com/ggtime/", out["problems"][1]["body"])
        # pkgdown url differs from href and doesn't answer: lint added
        self.assertEqual(len(out["lint"]["ggtime"]), 2)
        self.assertIn("https://ggtime.example.org/", out["lint"]["ggtime"][1])
        self.assertNotIn("distributional", out["lint"])
        # proposal preview facts
        new = out["proposal"]["new"][0]
        self.assertEqual(new["docs_check"], {"ok": False, "detail": "HTTP 404"})
        self.assertEqual(new["logo_url"], "https://raw.githubusercontent.com/"
                         "mitchelloharawild/grafts/main/man/figures/logo.png")
        self.assertEqual(out["proposal"]["moves"], [])
        # hub.json
        self.assertEqual(hub["hub_commit"], "c0ffee")
        self.assertEqual(hub["sites"]["mitchelloharawild/ggtime"],
                         {"state": "failing", "url": "https://pkg.mitchelloharawild.com/ggtime/"})
        self.assertNotIn("detail", hub["sites"]["mitchelloharawild/ggtime"])
        self.assertEqual(hub["listing"], self.collected["state"]["listing"])
        # robots: only the answering site's sitemap
        self.assertIn("Sitemap: https://pkg.mitchelloharawild.com/sitemap.xml\n", robots)
        self.assertIn("Sitemap: https://pkg.mitchelloharawild.com/distributional/sitemap.xml", robots)
        self.assertNotIn("ggtime", robots)

    def test_unchanged_when_live_equal(self):
        fake = FakeChecker()
        hub, _, out = self.run_assemble(fake)
        live = copy.deepcopy(hub)
        live["date"] = "2026-01-01T00:00:00Z"
        live["run_url"] = None
        _, _, out2 = self.run_assemble(fake, live=live)
        self.assertFalse(out2["changed"])

    def test_live_not_ok_is_changed(self):
        fake = FakeChecker()
        hub, _, _ = self.run_assemble(fake)
        self.collected["live_ok"] = False
        _, _, out = self.run_assemble(fake, live=copy.deepcopy(hub))
        self.assertTrue(out["changed"])

    def test_no_fetch(self):
        fake = FakeChecker()
        _, robots, out = self.run_assemble(fake, fetch=False)
        self.assertEqual(fake.calls, [])
        self.assertEqual(out["proposal"]["new"][0]["docs_check"]["ok"], None)
        self.assertEqual(robots.count("Sitemap:"), 1)


class TestMain(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.tmp / "gh_out"),
                                                "GITHUB_SHA": "f" * 40}, clear=False)
        self.env.start()
        for k in ("GITHUB_RUN_ID", "GITHUB_REPOSITORY"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_error_is_fatal(self):
        bad = self.tmp / "_quarto.yml"
        bad.write_text("hub:\n  maintainer: x@y\n  bogus: 1\n")
        rc = check.main(["--config", str(bad), "--collected", str(FIX / "collected.json"),
                         "--live", str(FIX / "live.json"), "--out-dir", str(self.tmp), "--no-fetch"])
        self.assertEqual(rc, 1)
        out = json.loads((self.tmp / "outcome.json").read_text())
        self.assertIn("bogus", out["fatal"])
        self.assertFalse(out["changed"])
        self.assertEqual((self.tmp / "gh_out").read_text(), "changed=false\n")

    def test_missing_collected_is_fatal(self):
        rc = check.main(["--config", str(ROOT / "_quarto.yml"),
                         "--collected", str(self.tmp / "nope.json"),
                         "--live", str(FIX / "live.json"), "--out-dir", str(self.tmp)])
        self.assertEqual(rc, 1)
        self.assertIn("collect", json.loads((self.tmp / "outcome.json").read_text())["fatal"])

    def test_no_fetch_run_writes_files(self):
        rc = check.main(["--config", str(ROOT / "_quarto.yml"),
                         "--collected", str(FIX / "collected.json"),
                         "--live", str(FIX / "live.json"), "--out-dir", str(self.tmp), "--no-fetch"])
        self.assertEqual(rc, 0)
        hub = json.loads((self.tmp / "hub.json").read_text())
        out = json.loads((self.tmp / "outcome.json").read_text())
        self.assertEqual(hub["hub_commit"], "f" * 40)
        self.assertTrue(out["changed"])
        for item in json.loads((self.tmp / "latest.json").read_text())["items"]:
            self.assertTrue(all(isinstance(item[k], str) and item[k]
                                for k in ("title", "subtitle", "date", "href")))
        self.assertTrue((self.tmp / "robots.txt").read_text().startswith("User-agent: *"))
        self.assertEqual((self.tmp / "gh_out").read_text(), "changed=true\n")


if __name__ == "__main__":
    unittest.main()
