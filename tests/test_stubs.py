import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import stubs  # noqa: E402

ANALYTICS = '<script async src="https://track.example/js/pa.js"></script>\n'

CONFIG = """\
website:
  site-url: https://pkg.example.com
hub:
  maintainer: me@example.com
  redirects:
{redirects}
"""


class StubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.site = self.dir / "_site"
        self.site.mkdir()
        (self.dir / "analytics.html").write_text(ANALYTICS, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, redirects: str):
        cfg = self.dir / "_quarto.yml"
        cfg.write_text(CONFIG.format(redirects=redirects), encoding="utf-8")
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = stubs.main(["--config", str(cfg), "--site", str(self.site),
                               "--analytics", str(self.dir / "analytics.html")])
        return code, out.getvalue(), err.getvalue()

    def test_root_relative_and_absolute_targets(self):
        code, out, err = self.run_main(
            "    ggfoo: /ggbar/\n    oldpkg: https://other.example.org/new/\n")
        self.assertEqual(code, 0, err)
        page = (self.site / "ggfoo" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta http-equiv="refresh" content="0; url=https://pkg.example.com/ggbar/">', page)
        self.assertIn('<link rel="canonical" href="https://pkg.example.com/ggbar/">', page)
        self.assertIn('<a href="https://pkg.example.com/ggbar/">', page)
        self.assertIn(ANALYTICS.strip(), page)
        other = (self.site / "oldpkg" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<link rel="canonical" href="https://other.example.org/new/">', other)

    def test_values_are_escaped(self):
        page = stubs.stub_html('a"b', 'https://x.example/?a=1&b="<x>"', "")
        self.assertIn('href="https://x.example/?a=1&amp;b=&quot;&lt;x&gt;&quot;"', page)
        self.assertNotIn('"<x>"', page)
        self.assertIn("Moved: a&quot;b", page)

    def test_refuses_to_overwrite(self):
        (self.site / "ggfoo").mkdir()
        existing = self.site / "ggfoo" / "index.html"
        existing.write_text("keep me", encoding="utf-8")
        code, _, err = self.run_main("    ggfoo: /ggbar/\n    other: /new/\n")
        self.assertEqual(code, 1)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep me")
        self.assertFalse((self.site / "other").exists(), "nothing is written when one stub fails")

    def test_refuses_reserved_names(self):
        for name in ("logos", "site_libs", "hub.json", "latest.json", "theme", ".."):
            with self.subTest(name=name):
                with self.assertRaises(stubs.StubError):
                    stubs.write_stubs({name: "/x/"}, self.site, "https://pkg.example.com", "")

    def test_no_redirects_writes_nothing(self):
        code, out, err = self.run_main("    {}\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(list(self.site.iterdir()), [])

    def test_bad_config_fails(self):
        code, _, err = self.run_main("    a/b: /x/\n")
        self.assertEqual(code, 1)
        self.assertIn("single path segment", err)

    def test_missing_site_dir_fails(self):
        self.site.rmdir()
        code, _, err = self.run_main("    ggfoo: /ggbar/\n")
        self.assertEqual(code, 1)
        self.assertIn("quarto render", err)


if __name__ == "__main__":
    unittest.main()
