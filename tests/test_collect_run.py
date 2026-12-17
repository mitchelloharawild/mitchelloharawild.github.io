"""Whole runs of scripts/collect.py against tests/fixtures/github.json (no network)."""

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

import collect  # noqa: E402
import yaml  # noqa: E402
from hubconfig import load_config, parse_hub  # noqa: E402
from hublib.net import FixtureNet  # noqa: E402

FIXTURE = json.loads((HERE / "fixtures" / "github.json").read_text())
CONFIG = HERE / "fixtures" / "hub.yml"
LIVE = "GET https://pkg.mitchelloharawild.com/hub.json"
OWN = "/users/mitchelloharawild/repos?per_page=100&type=owner"


def config(**changes):
    hub = yaml.safe_load(CONFIG.read_text())["hub"]
    hub = copy.deepcopy(hub)
    for k, v in changes.items():
        hub[k] = v
    return parse_hub(hub)


class Run:
    """One collect run in a temporary root."""

    def __init__(self, fx=None, cfg=None, search=True, commit="c1", refresh=False):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.net = FixtureNet(copy.deepcopy(fx or FIXTURE))
        self.out = collect.collect(self.net, cfg or load_config(CONFIG), self.root,
                                   search=search, commit=commit, refresh=refresh)
        collect.write_outputs(self.root, dict(self.out))
        self.state = self.out["state"]
        self.names = [c["name"] for c in self.state["listing"]]
        self.cards = {c["name"]: c for c in self.state["listing"]}

    def graphql_repos(self):
        return [c for c in self.net.calls if c == "GRAPHQL"]

    def close(self):
        self.tmp.cleanup()


def with_live(state, fx=None, logos=True):
    """The fixture, with `state` served as the live hub.json (and its logos)."""
    fx = copy.deepcopy(fx or FIXTURE)
    fx["http"][LIVE] = {"status": 200, "headers": {}, "text": json.dumps(state)}
    if logos:
        for c in state["listing"]:
            if c.get("image"):
                fx["http"][f"GET https://pkg.mitchelloharawild.com/{c['image']}"] = {
                    "status": 200, "headers": {}, "text": f"<svg>live {c['name']}</svg>"}
    return fx


def own_repo(fx, name):
    return next(r for r in fx["rest"][OWN]["data"] if r["name"] == name)


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = Run()

    @classmethod
    def tearDownClass(cls):
        cls.r.close()

    def test_no_misses(self):
        self.assertEqual(self.r.net.misses, [])

    def test_listed_and_order(self):
        # time-series (ggtime, tsibble), documents (grafts), then Other (vitae)
        self.assertEqual(self.r.names, ["ggtime", "tsibble", "grafts", "vitae"])

    def test_discovery(self):
        new = self.r.out["proposal"]["new"]
        self.assertEqual([p["key"] for p in new], ["hextile"])
        self.assertEqual(new[0]["card"]["name"], "hextile")
        self.assertFalse(new[0]["categories_warning"])
        self.assertNotIn("calcal", json.dumps(self.r.state["repos"]))   # forks aren't read

    def test_not_a_package(self):
        probs = self.r.out["problems"]
        self.assertEqual([(p["kind"], p["key"]) for p in probs],
                         [("not-a-package", "mitchelloharawild/workshop-fable-2025")])
        self.assertIn("NAMESPACE", probs[0]["body"])

    def test_cards(self):
        c = self.r.cards
        self.assertEqual(c["ggtime"]["cran"], "1.2.0")
        self.assertEqual(c["ggtime"]["image"], "logos/ggtime.svg")
        self.assertTrue((self.r.root / "logos" / "ggtime.svg").exists())
        self.assertEqual(c["vitae"]["image"], "logos/vitae.svg")            # from hex/
        self.assertEqual(c["vitae"]["lifecycle"], "superseded")             # README badge
        self.assertEqual(c["tsibble"]["owner"], "tidyverts")
        self.assertEqual(c["tsibble"]["lifecycle"], "stable")               # no badge, on CRAN
        self.assertEqual(c["tsibble"]["universe"], "tidyverts")
        self.assertEqual(c["grafts"]["href"], "https://github.com/mitchelloharawild/grafts")   # no site
        self.assertNotIn("cran", c["grafts"])
        self.assertEqual(c["ggtime"]["group-order"], 1)
        self.assertEqual(c["vitae"]["group"], "other")

    def test_lint(self):
        lint = self.r.out["lint"]
        self.assertIn("no `group`", " ".join(lint["vitae"]))
        self.assertIn("no website", " ".join(lint["grafts"]))
        self.assertNotIn("ggtime", lint)

    def test_cran_state(self):
        cran = self.r.state["cran"]
        self.assertEqual(cran["ggtime"]["status"], "release")
        self.assertEqual(cran["grafts"]["status"], "never")
        self.assertEqual(cran["hextile"]["status"], "never")

    def test_maintainer_search_used(self):
        calls = self.r.net.calls
        self.assertTrue(any("cran.r-universe.dev/api/search" in c for c in calls))
        self.assertTrue(any("//r-universe.dev/api/search" in c for c in calls))
        # found by the search: no per-package request
        self.assertNotIn("GET https://cran.r-universe.dev/api/packages/ggtime", calls)
        self.assertIn("GET https://cran.r-universe.dev/api/packages/hextile", calls)
        self.assertEqual(self.r.out["missing"], [{"package": "elsewherepkg", "universe": "someorg"}])

    def test_outputs(self):
        root = self.r.root
        items = yaml.safe_load((root / "_data" / "packages.yml").read_text())
        self.assertEqual([i["name"] for i in items], self.r.names)
        self.assertIsInstance(items[0]["updated"], str)
        col = json.loads((root / "_build" / "collected.json").read_text())
        for k in ("state", "live_ok", "added", "removed", "proposal", "problems", "lint", "notes", "missing"):
            self.assertIn(k, col)
        self.assertNotIn("sites", col["state"])
        self.assertEqual(json.loads((root / "_build" / "live.json").read_text()), None)
        self.assertFalse(col["live_ok"])
        self.assertEqual(col["added"], sorted(self.r.names, key=str.lower))

    def test_state_shape(self):
        s = self.r.state
        self.assertEqual(s["version"], 1)
        self.assertEqual(s["hub_commit"], "c1")
        st = s["repos"]["mitchelloharawild/ggtime"]
        self.assertEqual(st["kind"], "package")
        self.assertEqual(st["package"]["logo"]["path"], "man/figures/logo.svg")
        self.assertEqual(s["repos"]["mitchelloharawild/grafts"]["kind"], "no-site")
        self.assertEqual(s["repos"]["mitchelloharawild/workshop-fable-2025"]["kind"], "not-package")


class TestNoMaintainerSearch(unittest.TestCase):
    def test_flag(self):
        run = Run(search=False)
        try:
            self.assertEqual(run.net.misses, [])
            calls = "\n".join(run.net.calls)
            self.assertNotIn("search", calls)
            self.assertNotIn("maintainer", calls)        # no email leaves the machine
            self.assertNotIn("@", calls)
            self.assertEqual(run.names, ["ggtime", "tsibble", "grafts", "vitae"])
            self.assertEqual(run.cards["ggtime"]["cran"], "1.2.0")
            self.assertEqual(run.cards["tsibble"]["universe"], "tidyverts")
            self.assertEqual(run.out["missing"], [])
            self.assertTrue(any("--no-maintainer-search" in n for n in run.out["notes"]))
        finally:
            run.close()


class TestChangeDetection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        first = Run()
        cls.state = first.state
        first.close()

    def test_nothing_changed_no_graphql(self):
        run = Run(with_live(self.state))
        try:
            self.assertEqual(run.graphql_repos(), [])
            self.assertEqual(run.names, ["ggtime", "tsibble", "grafts", "vitae"])
            self.assertEqual(run.out["added"], [])
            self.assertEqual(run.out["removed"], [])
            # logos of unchanged repos come from the live site
            self.assertEqual((run.root / "logos" / "ggtime.svg").read_text(), "<svg>live ggtime</svg>")
            self.assertTrue(run.out["live_ok"])
            self.assertEqual(run.state["repos"], self.state["repos"] | run.state["repos"])
        finally:
            run.close()

    def test_only_changed_repo_read(self):
        fx = with_live(self.state)
        own_repo(fx, "ggtime")["pushed_at"] = "2027-01-01T00:00:00Z"
        run = Run(fx)
        try:
            gq = [c for c in run.net.calls if c == "GRAPHQL"]
            self.assertEqual(len(gq), 1)
            self.assertEqual(run.state["repos"]["mitchelloharawild/ggtime"]["pushed_at"], "2027-01-01T00:00:00Z")
            # ggtime's logo is downloaded fresh, vitae's copied from the live site
            self.assertNotIn("live", (run.root / "logos" / "ggtime.svg").read_text())
            self.assertEqual((run.root / "logos" / "vitae.svg").read_text(), "<svg>live vitae</svg>")
            self.assertIn("read 1 repo", " ".join(run.out["notes"]))
        finally:
            run.close()

    def test_failed_read_keeps_old_pushed_at(self):
        fx = with_live(self.state)
        old = own_repo(fx, "ggtime")["pushed_at"]
        own_repo(fx, "ggtime")["pushed_at"] = "2027-01-01T00:00:00Z"
        fx["graphql"]["mitchelloharawild/ggtime"] = None      # the read fails
        run = Run(fx)
        try:
            st = run.state["repos"]["mitchelloharawild/ggtime"]
            self.assertEqual(st["pushed_at"], old)
            self.assertEqual(st["kind"], "package")
            self.assertIn("ggtime", run.names)                 # still listed from its last state
            self.assertIn("couldn't be read", " ".join(run.out["notes"]))
        finally:
            run.close()

    def test_hub_commit_change_reads_all(self):
        run = Run(with_live(self.state), commit="c2")
        try:
            self.assertEqual(len(run.graphql_repos()), 1)
            self.assertIn("read 6 repo", " ".join(run.out["notes"]))
        finally:
            run.close()

    def test_refresh_ignores_cache(self):
        run = Run(with_live(self.state), refresh=True)
        try:
            self.assertEqual(len(run.graphql_repos()), 1)
            self.assertTrue(run.out["live_ok"])
        finally:
            run.close()

    def test_default_branch_change(self):
        fx = with_live(self.state)
        own_repo(fx, "vitae")["default_branch"] = "master"
        fx["graphql"]["mitchelloharawild/vitae"] = copy.deepcopy(FIXTURE["graphql"]["mitchelloharawild/vitae"])
        run = Run(fx)
        try:
            self.assertEqual(len(run.graphql_repos()), 1)
            self.assertEqual(run.state["repos"]["mitchelloharawild/vitae"]["default_branch"], "master")
        finally:
            run.close()

    def test_volatile_fields_not_cached(self):
        fx = with_live(self.state)
        own_repo(fx, "ggtime")["topics"] = ["icons"]
        own_repo(fx, "ggtime")["archived"] = True
        run = Run(fx)
        try:
            self.assertEqual(run.graphql_repos(), [])
            self.assertEqual(run.cards["ggtime"]["categories"], ["Icons"])
            self.assertTrue(run.cards["ggtime"]["archived"])
        finally:
            run.close()

    def test_archived_cran_remembered(self):
        state = copy.deepcopy(self.state)
        state["cran"]["grafts"] = {"status": "archived", "version": None, "date": None,
                                   "archived_date": "2020-01-01"}
        fx = with_live(state)
        del fx["http"]["GET https://cran.r-project.org/web/packages/grafts/"]
        run = Run(fx)
        try:
            self.assertEqual(run.net.misses, [])            # CRAN wasn't asked again
            self.assertTrue(run.cards["grafts"]["cran-archived"])
            self.assertEqual(run.cards["grafts"]["cran-archived-date"], "2020-01-01")
        finally:
            run.close()

    def test_removed_vs_live(self):
        cfg = config(packages={"ggtime": {"group": "time-series"}})
        run = Run(with_live(self.state), cfg=cfg)
        try:
            self.assertEqual(run.names, ["ggtime"])
            self.assertEqual(run.out["removed"], ["grafts", "tsibble", "vitae"])
        finally:
            run.close()


class TestMoves(unittest.TestCase):
    def test_own_rename_with_redirect(self):
        fx = copy.deepcopy(FIXTURE)
        fx["rest"]["/repos/mitchelloharawild/ggtime-old"] = {"status": 200, "data": own_repo(fx, "ggtime")}
        cfg = config(packages={"ggtime-old": {"group": "time-series"}, "vitae": None})
        run = Run(fx, cfg=cfg)
        try:
            moves = run.out["proposal"]["moves"]
            self.assertEqual(len(moves), 1)
            m = moves[0]
            self.assertEqual((m["old_key"], m["new_key"]), ("ggtime-old", "ggtime"))
            self.assertEqual(m["old_url"], "https://pkg.mitchelloharawild.com/ggtime-old/")
            self.assertEqual(m["new_url"], "https://pkg.mitchelloharawild.com/ggtime/")
            self.assertEqual(m["redirect"], {"ggtime-old": "/ggtime/"})
            self.assertIn("ggtime", run.names)                              # followed at once
            self.assertEqual(run.cards["ggtime"]["group"], "time-series")    # matched to its entry
            self.assertNotIn("ggtime", [p["key"] for p in run.out["proposal"]["new"]])
        finally:
            run.close()

    def test_transfer_elsewhere_no_redirect(self):
        fx = copy.deepcopy(FIXTURE)
        fx["rest"]["/repos/tidyverts/tsibble-old"] = fx["rest"]["/repos/tidyverts/tsibble"]
        cfg = config(packages={"tidyverts/tsibble-old": None})
        run = Run(fx, cfg=cfg)
        try:
            m = run.out["proposal"]["moves"][0]
            self.assertEqual((m["old_key"], m["new_key"]), ("tidyverts/tsibble-old", "tidyverts/tsibble"))
            self.assertIsNone(m["redirect"])
            self.assertIsNone(m["old_url"])
        finally:
            run.close()

    def test_existing_redirect_not_proposed_again(self):
        fx = copy.deepcopy(FIXTURE)
        fx["rest"]["/repos/mitchelloharawild/ggtime-old"] = {"status": 200, "data": own_repo(fx, "ggtime")}
        cfg = config(packages={"ggtime-old": None}, redirects={"ggtime-old": "/ggtime/"})
        run = Run(fx, cfg=cfg)
        try:
            self.assertIsNone(run.out["proposal"]["moves"][0]["redirect"])
        finally:
            run.close()

    def test_gone_repo(self):
        fx = copy.deepcopy(FIXTURE)
        fx["rest"]["/repos/tidyverts/tsibble"] = {"status": 404, "data": {"message": "Not Found"}}
        run = Run(fx)
        try:
            self.assertNotIn("tsibble", run.names)
            self.assertIn("gone", " ".join(run.out["notes"]))
            self.assertEqual(run.out["problems"][0]["kind"], "not-a-package")   # only the workshop
        finally:
            run.close()


class TestDuplicatesAndExclusions(unittest.TestCase):
    def test_duplicate_name_own_wins(self):
        fx = copy.deepcopy(FIXTURE)
        copy_repo = dict(own_repo(fx, "ggtime"), full_name="someorg/ggtime", html_url="https://github.com/someorg/ggtime")
        fx["rest"]["/repos/someorg/ggtime"] = {"status": 200, "data": copy_repo}
        fx["graphql"]["someorg/ggtime"] = copy.deepcopy(fx["graphql"]["mitchelloharawild/ggtime"])
        cfg = config(packages={"someorg/ggtime": None, "ggtime": None})
        run = Run(fx, cfg=cfg)
        try:
            self.assertEqual(run.names, ["ggtime"])
            self.assertEqual(run.cards["ggtime"]["repo"], "mitchelloharawild/ggtime")
            dup = [p for p in run.out["problems"] if p["kind"] == "duplicate-name"]
            self.assertEqual(len(dup), 1)
            self.assertEqual(dup[0]["key"], "ggtime")
        finally:
            run.close()

    def test_listed_false(self):
        cfg = config(packages={"ggtime": None, "hextile": {"listed": False}})
        run = Run(cfg=cfg)
        try:
            self.assertEqual(run.names, ["ggtime"])
            # hextile isn't proposed; vitae (no entry here) is
            self.assertEqual([p["key"] for p in run.out["proposal"]["new"]], ["vitae"])
        finally:
            run.close()

    def test_cran_name_clash_rejected(self):
        fx = copy.deepcopy(FIXTURE)
        url = "GET https://cran.r-universe.dev/api/packages/grafts"
        fx["http"][url] = {"status": 200, "headers": {}, "text": json.dumps({
            "Package": "grafts", "Version": "9.9.9", "URL": "https://github.com/someone-else/grafts",
            "BugReports": "https://github.com/someone-else/grafts/issues", "Date/Publication": "2020-01-01 00:00:00 UTC"})}
        run = Run(fx, search=False)
        try:
            self.assertNotIn("cran", run.cards["grafts"])
            self.assertTrue(any("doesn't name" in n for n in run.out["notes"]))
        finally:
            run.close()

    def test_cran_archived_lookup(self):
        fx = copy.deepcopy(FIXTURE)
        fx["http"]["GET https://cran.r-project.org/web/packages/grafts/"] = {"status": 200, "headers": {}, "text": (
            "<p>Package 'grafts' was removed from the CRAN repository.</p>"
            "<p>Archived on 2023-10-16 at the request of the maintainer.</p>")}
        run = Run(fx, search=False)
        try:
            c = run.cards["grafts"]
            self.assertTrue(c["cran-archived"])
            self.assertEqual(c["cran-archived-date"], "2023-10-16")
            self.assertEqual(c["cran-url"], "https://cran.r-project.org/package=grafts")
            self.assertEqual(c["lifecycle"], "experimental")      # README badge first
            self.assertEqual(run.state["cran"]["grafts"]["status"], "archived")
            self.assertTrue(any("matched by name only" in n for n in run.out["notes"]))
        finally:
            run.close()

    def test_runiverse_outage_keeps_live(self):
        first = Run()
        state = first.state
        first.close()
        fx = with_live(state)
        for k in list(fx["http"]):
            if "r-universe.dev" in k:
                fx["http"][k] = {"status": 503, "headers": {}, "text": ""}
        run = Run(fx)
        try:
            self.assertEqual(run.cards["ggtime"]["cran"], "1.2.0")
            self.assertEqual(run.cards["ggtime"]["universe"], "mitchelloharawild")
            self.assertTrue(any("kept the live CRAN status" in n for n in run.out["notes"]))
        finally:
            run.close()


class TestMain(unittest.TestCase):
    def test_config_error_exit_1(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "_quarto.yml"
            p.write_text("hub:\n  maintainer: x@example.org\n  packages:\n    ggtime:\n      colour: red\n")
            with contextlib.redirect_stderr(io.StringIO()):
                rc = collect.main(["--root", d, "--fixture", str(HERE / "fixtures" / "github.json")])
            self.assertEqual(rc, 1)

    def test_fixture_cli(self):
        with tempfile.TemporaryDirectory() as d:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = collect.main(["--root", d, "--config", str(CONFIG), "--hub-commit", "x",
                                   "--fixture", str(HERE / "fixtures" / "github.json")])
            self.assertEqual(rc, 0)
            self.assertTrue((Path(d) / "_data" / "packages.yml").exists())
            self.assertTrue((Path(d) / "_build" / "collected.json").exists())


if __name__ == "__main__":
    unittest.main()
