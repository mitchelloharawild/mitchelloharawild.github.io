"""Unit tests for scripts/hublib/parse.py and collect.py's pure helpers (no network)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import collect  # noqa: E402
from hubconfig import Entry, parse_hub  # noqa: E402
from hublib import parse as P  # noqa: E402


class TestDCF(unittest.TestCase):
    TEXT = (
        "Package: ggfoo\n"
        "Type: Package\n"
        "Title: Grammar of\n"
        "    Foo   Graphics\n"
        "Version: 1.2.0.9000\n"
        "Authors@R: c(\n"
        "    person(\"A\", \"B\", email = \"a@example.org\"))\n"
        "Description: First paragraph runs\n"
        "    over two lines <doi:10.1/x>.\n"
        "    .\n"
        "    Second paragraph.\n"
        "URL: https://github.com/mitchelloharawild/ggfoo,\n"
        "    https://pkg.mitchelloharawild.com/ggfoo/\n"
        "BugReports: https://github.com/mitchelloharawild/ggfoo/issues\n"
        "package: lowercase field is a different field\n"
        "\n"
        "Package: second-record-ignored\n"
    )

    def test_fields_and_continuations(self):
        d = P.parse_dcf(self.TEXT)
        self.assertEqual(d["Package"], "ggfoo")
        self.assertEqual(P.collapse(d["Title"]), "Grammar of Foo Graphics")
        self.assertEqual(d["Version"], "1.2.0.9000")
        self.assertIn("person(", d["Authors@R"])

    def test_case_sensitive(self):
        d = P.parse_dcf(self.TEXT)
        self.assertEqual(d["package"], "lowercase field is a different field")
        self.assertEqual(d["Package"], "ggfoo")

    def test_paragraphs(self):
        d = P.parse_dcf(self.TEXT)
        self.assertEqual(P.paragraphs(d["Description"]),
                         ["First paragraph runs over two lines <doi:10.1/x>.", "Second paragraph."])

    def test_first_record_only(self):
        self.assertEqual(P.parse_dcf(self.TEXT)["Package"], "ggfoo")

    def test_urls_split_any_order(self):
        d = P.parse_dcf(self.TEXT)
        self.assertEqual(P.split_urls(d["URL"]), ["https://github.com/mitchelloharawild/ggfoo",
                                                  "https://pkg.mitchelloharawild.com/ggfoo/"])
        self.assertEqual(P.split_urls("https://a.org https://b.org,https://c.org"),
                         ["https://a.org", "https://b.org", "https://c.org"])

    def test_crlf_and_tabs(self):
        d = P.parse_dcf("Package: x\r\nTitle: A\r\n\tB\r\nVersion: 1\r\n")
        self.assertEqual(P.collapse(d["Title"]), "A B")

    def test_malformed_line_ignored(self):
        d = P.parse_dcf("Package: x\nnot a field\nVersion: 1\n")
        self.assertEqual(d, {"Package": "x", "Version": "1"})


class TestLinkify(unittest.TestCase):
    def test_escape(self):
        self.assertEqual(P.linkify("a < b & 'c' \"d\""), "a &lt; b &amp; &#39;c&#39; &quot;d&quot;")

    def test_doi(self):
        self.assertEqual(
            P.linkify("See <doi:10.18637/jss.v040.i03>."),
            "See &lt;<a href='https://doi.org/10.18637/jss.v040.i03'>doi:10.18637/jss.v040.i03</a>&gt;.")

    def test_doi_case_ignored(self):
        self.assertIn("href='https://doi.org/10.1/X'>doi:10.1/X</a>", P.linkify("<DOI:10.1/X>"))

    def test_arxiv(self):
        self.assertEqual(P.linkify("<arXiv:1234.5678>"),
                         "&lt;<a href='https://arxiv.org/abs/1234.5678'>arXiv:1234.5678</a>&gt;")
        self.assertIn("arxiv.org/abs/1234.5678", P.linkify("<arxiv:1234.5678>"))

    def test_urls(self):
        self.assertEqual(P.linkify("(<https://github.com/a/b>)"),
                         "(&lt;<a href='https://github.com/a/b'>https://github.com/a/b</a>&gt;)")
        self.assertIn("<a href='ftp://x.org/f'>", P.linkify("<ftp://x.org/f>"))
        self.assertIn("<a href='http://x.org'>", P.linkify("<http://x.org>"))

    def test_url_with_ampersand_not_linked(self):
        # as pkgdown: the escaped `&` ends the match
        self.assertNotIn("<a ", P.linkify("<https://x.org/?a=1&b=2>"))

    def test_bare_url_and_quotes_untouched(self):
        self.assertEqual(P.linkify("https://x.org 'ggplot2'"), "https://x.org &#39;ggplot2&#39;")


class TestLifecycle(unittest.TestCase):
    def test_usethis_badge(self):
        md = ("# pkg\n[![Lifecycle:\nexperimental](https://img.shields.io/badge/lifecycle-experimental-orange.svg)]"
              "(https://lifecycle.r-lib.org/articles/stages.html#experimental)\n")
        self.assertEqual(P.readme_lifecycle(md), "experimental")

    def test_first_badge_wins(self):
        md = ("[![CRAN](https://www.r-pkg.org/badges/version/x)](https://cran.r-project.org/package=x)\n"
              "[![lifecycle](https://img.shields.io/badge/lifecycle-stable-brightgreen.svg)](x)\n"
              "[![l2](https://img.shields.io/badge/lifecycle-deprecated-red.svg)](y)\n")
        self.assertEqual(P.readme_lifecycle(md), "stable")

    def test_link_only_and_old_forms(self):
        self.assertEqual(P.readme_lifecycle("[x](https://www.tidyverse.org/lifecycle/#maturing)"), "maturing")
        self.assertEqual(P.readme_lifecycle('<img src="man/figures/lifecycle-retired.svg">'), "retired")
        self.assertEqual(P.readme_lifecycle("[![l](https://img.shields.io/badge/lifecycle-soft--deprecated-orange.svg)](z)"),
                         "soft-deprecated")
        self.assertEqual(P.readme_lifecycle("[lc]: https://lifecycle.r-lib.org/articles/stages.html#superseded\n"),
                         "superseded")

    def test_no_badge(self):
        self.assertIsNone(P.readme_lifecycle("# pkg\nNo badges here. lifecycle is a word.\n"))
        self.assertIsNone(P.readme_lifecycle(None))

    def test_map_stage(self):
        for s in P.STAGES:
            self.assertEqual(P.map_stage(s), s)
        self.assertEqual(P.map_stage("maturing"), "experimental")
        self.assertEqual(P.map_stage("questioning"), "stable")
        self.assertEqual(P.map_stage("dormant"), "stable")
        for s in ("retired", "soft-deprecated", "defunct", "archived"):
            self.assertEqual(P.map_stage(s), "deprecated")
        self.assertIsNone(P.map_stage("wobbly"))

    def test_precedence(self):
        e = Entry(key="x", repo="mitchelloharawild/x", lifecycle="superseded")
        self.assertEqual(collect.lifecycle_of(e, {"readme_lifecycle": "stable"}, None), "superseded")
        self.assertEqual(collect.lifecycle_of(None, {"readme_lifecycle": "maturing"}, {"status": "release"}),
                         "experimental")
        self.assertEqual(collect.lifecycle_of(None, {"readme_lifecycle": "wobbly"}, {"status": "release"}), "stable")
        self.assertEqual(collect.lifecycle_of(None, {}, {"status": "archived"}), "stable")
        self.assertEqual(collect.lifecycle_of(None, {}, {"status": "never"}), "experimental")
        self.assertEqual(collect.lifecycle_of(None, {}, None), "experimental")

    def test_unknown_stage_linted(self):
        lint = collect.package_lint({"readme_lifecycle": "wobbly", "urls": []}, "a/b", "package")
        self.assertTrue(any("unknown stage `wobbly`" in m for m in lint))


def _tree(**files):
    return {n: {"name": n, "type": "blob", "oid": f"oid-{n}", "object": {"byteSize": s}} for n, s in files.items()}


class TestLogos(unittest.TestCase):
    def test_order_svg_first(self):
        logo, skipped = collect.choose_logo(
            "pkg", _tree(**{"logo.svg": 10, "logo.png": 10}), _tree(**{"logo.png": 10}), _tree(**{"pkg.svg": 10}))
        self.assertEqual(logo["path"], "logo.svg")
        self.assertEqual(logo["ext"], "svg")
        logo, _ = collect.choose_logo("pkg", {}, _tree(**{"logo.svg": 5, "logo.png": 5}), {})
        self.assertEqual(logo["path"], "man/figures/logo.svg")

    def test_hex_svg_beats_figures_png(self):
        logo, _ = collect.choose_logo("hexmap", {}, _tree(**{"logo.png": 10}), _tree(**{"hexmap.svg": 10}))
        self.assertEqual(logo["path"], "hex/hexmap.svg")

    def test_png_fallbacks(self):
        logo, _ = collect.choose_logo("p", _tree(**{"logo.png": 3}), {}, _tree(**{"p.png": 3}))
        self.assertEqual(logo["path"], "logo.png")
        logo, _ = collect.choose_logo("p", {}, {}, _tree(**{"p.png": 3, "other.svg": 3}))
        self.assertEqual((logo["path"], logo["ext"]), ("hex/p.png", "png"))

    def test_cap(self):
        cap = collect.LOGO_CAP
        logo, skipped = collect.choose_logo("p", {}, _tree(**{"logo.svg": cap + 1, "logo.png": cap}), {})
        self.assertEqual(logo["path"], "man/figures/logo.png")
        self.assertEqual(skipped, [{"path": "man/figures/logo.svg", "size": cap + 1}])
        logo, skipped = collect.choose_logo("p", {}, _tree(**{"logo.png": cap + 1}), {})
        self.assertIsNone(logo)
        lint = collect.package_lint({"logo": None, "logos_skipped": skipped, "urls": []}, "a/b", "package")
        self.assertIn("no logo under 500 KB", lint)
        self.assertTrue(any("over 500 KB" in m for m in lint))

    def test_none(self):
        self.assertEqual(collect.choose_logo("p", {}, {}, {}), (None, []))


class TestRepoMatching(unittest.TestCase):
    def test_names_repo(self):
        self.assertTrue(P.names_repo("https://github.com/tidyverts/fable, https://fable.tidyverts.org", "tidyverts/fable"))
        self.assertTrue(P.names_repo("https://github.com/TidyVerts/Fable/issues", "tidyverts/fable"))
        self.assertTrue(P.names_repo("https://github.com/tidyverts/fable.git", "tidyverts/fable"))
        self.assertFalse(P.names_repo("https://github.com/mitchelloharawild/fable.prophet", "mitchelloharawild/fable"))
        self.assertFalse(P.names_repo("https://github.com/someone/fable", "tidyverts/fable"))
        self.assertFalse(P.names_repo(None, "a/b"))

    def test_is_github(self):
        self.assertTrue(P.is_github_url("https://github.com/a/b"))
        self.assertTrue(P.is_github_url("http://www.github.com/a"))
        self.assertFalse(P.is_github_url("https://a.github.io/b/"))
        self.assertFalse(P.is_github_url("https://pkg.mitchelloharawild.com/x/"))


CFG = parse_hub({
    "maintainer": "maintainer@example.org",
    "categories": {"time-series": "Time series", "ggplot2": "ggplot2", "icons": "Icons"},
    "groups": {"ts": {"name": "TS", "blurb": "b", "color": "#0F766E"},
               "gfx": {"name": "Graphics", "color": "#B4530A"}},
    "packages": {"a": {"group": "gfx"}, "b": {"group": "ts", "categories": ["icons"]}, "c": None},
})


class TestMapping(unittest.TestCase):
    def _st(self, name, **pk):
        base = {"name": name, "title": "T", "description_html": "D", "version": "1.0", "urls": [],
                "bug_reports": None, "href": None, "logo": None, "committed_date": "2026-01-02T03:04:05Z"}
        base.update(pk)
        return {"full_name": f"mitchelloharawild/{name}", "package": base}

    def test_card_fields(self):
        rest = {"full_name": "tidyverts/b", "topics": ["ggplot2", "time-series", "tidyverts"], "archived": True}
        st = self._st("b", href="https://b.org/", bug_reports="https://github.com/tidyverts/b/issues")
        c = collect.make_card(st, rest, CFG.entry("mitchelloharawild/b"), CFG,
                              {"status": "release", "version": "0.9", "date": "2025-01-01"}, "tidyverts", "logos/b.svg")
        self.assertEqual(c["repo"], "tidyverts/b")
        self.assertEqual(c["cran"], "0.9")
        self.assertEqual(c["cran-date"], "2025-01-01")
        self.assertEqual(c["cran-url"], "https://cran.r-project.org/package=b")
        self.assertNotIn("cran-archived", c)
        self.assertEqual(c["href"], "https://b.org/")
        self.assertEqual(c["issues"], "https://github.com/tidyverts/b/issues")
        self.assertEqual(c["universe-url"], "https://tidyverts.r-universe.dev/b")
        self.assertEqual(c["image-alt"], "b hex logo")
        self.assertEqual(c["categories"], ["Icons"])           # the entry's categories replace topics
        self.assertEqual(c["lifecycle"], "stable")
        self.assertTrue(c["archived"])
        self.assertEqual(c["owner"], "tidyverts")
        self.assertEqual((c["group"], c["group-order"], c["group-color"]), ("ts", 1, "#0F766E"))
        self.assertEqual(c["updated"], "2026-01-02")
        self.assertNotIn("dev", c)

    def test_defaults_and_other_group(self):
        rest = {"full_name": "mitchelloharawild/c", "topics": ["icons", "time-series", "x"], "description": "gh <desc>"}
        st = self._st("c", description_html=None)
        c = collect.make_card(st, rest, CFG.entry("mitchelloharawild/c"), CFG,
                              {"status": "archived", "archived_date": "2023-10-16"}, None, None)
        self.assertEqual(c["categories"], ["Time series", "Icons"])   # hub: categories: order
        self.assertEqual(c["description"], "gh &lt;desc&gt;")
        self.assertEqual(c["href"], "https://github.com/mitchelloharawild/c")
        self.assertEqual(c["issues"], "https://github.com/mitchelloharawild/c/issues")
        self.assertTrue(c["cran-archived"])
        self.assertEqual(c["cran-archived-date"], "2023-10-16")
        self.assertIn("cran-url", c)
        self.assertNotIn("cran", c)
        self.assertNotIn("owner", c)
        self.assertNotIn("image", c)
        self.assertNotIn("universe", c)
        self.assertEqual((c["group"], c["group-name"], c["group-blurb"], c["group-color"], c["group-order"]),
                         ("other", "Other", "", "#475569", 99))

    def test_order(self):
        cards = [{"name": n, "group-order": g} for n, g in
                 [("zeta", 1), ("Alpha", 2), ("beta", 1), ("alpha2", 99), ("Gamma", 1)]]
        self.assertEqual([c["name"] for c in collect.sort_cards(cards)], ["beta", "Gamma", "zeta", "Alpha", "alpha2"])

    def test_sort_follows_entry_order_within_a_group(self):
        cards = [{"name": n, "group-order": g} for n, g in
                 [("fable.prophet", 1), ("fable", 1), ("tsibble", 1), ("new", 1), ("aaa", 1), ("vecvec", 2)]]
        pos = {"fable": 0, "tsibble": 1, "fable.prophet": 2, "vecvec": 3}
        self.assertEqual([c["name"] for c in collect.sort_cards(cards, pos)],
                         ["fable", "tsibble", "fable.prophet", "aaa", "new", "vecvec"])


class TestLint(unittest.TestCase):
    def test_lint(self):
        pk = {"urls": ["http://x.org/p/"], "bug_reports": None, "pkgdown_file": "_pkgdown.yml",
              "pkgdown_url": "https://pkg.mitchelloharawild.com/p/", "pkgdown_status": "HTTP 404",
              "href": "https://pkg.mitchelloharawild.com/p/", "logo": None, "logos_skipped": [],
              "title": "What the Package Does (One Line, Title Case)"}
        lint = collect.package_lint(pk, "mitchelloharawild/p", "package")
        text = "\n".join(lint)
        self.assertIn("doesn't include the package's site", text)
        self.assertIn("doesn't include the repo", text)
        self.assertIn("http://x.org/p/", text)
        self.assertIn("no `BugReports`", text)
        self.assertIn("doesn't answer 200 (HTTP 404)", text)
        self.assertIn("no logo", text)
        self.assertIn("template", text)

    def test_clean(self):
        pk = {"urls": ["https://github.com/a/p", "https://a.org/p"], "bug_reports": "https://github.com/a/p/issues",
              "pkgdown_file": "_pkgdown.yml", "pkgdown_url": "https://a.org/p/", "pkgdown_status": "HTTP 200",
              "href": "https://a.org/p/", "logo": {"path": "logo.svg"}, "logos_skipped": [], "title": "Good"}
        self.assertEqual(collect.package_lint(pk, "a/p", "package"), [])


if __name__ == "__main__":
    unittest.main()
