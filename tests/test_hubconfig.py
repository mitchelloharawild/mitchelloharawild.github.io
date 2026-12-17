import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from hubconfig import ConfigError, load_config, parse_hub  # noqa: E402

BASE = {
    "maintainer": "maintainer@example.org",
    "categories": {"time-series": "Time series"},
    "groups": {"ts": {"name": "Time series", "color": "#0F766E"}},
    "packages": {},
}


def hub(**over):
    h = {k: (dict(v) if isinstance(v, dict) else v) for k, v in BASE.items()}
    h.update(over)
    return h


class TestHubConfig(unittest.TestCase):
    def test_real_config_loads(self):
        cfg = load_config(ROOT / "_quarto.yml")
        listed = [e for e in cfg.entries.values() if e.listed]
        self.assertEqual(len(listed), 26)
        self.assertTrue(all(e.group for e in listed))
        self.assertEqual(cfg.entry("TIDYVERTS/fable").group, "time-series")

    def test_keys_normalised_to_repos(self):
        cfg = parse_hub(hub(packages={"ggtime": None, "tidyverts/fable": {"group": "ts"}}))
        self.assertEqual(cfg.entry("mitchelloharawild/ggtime").key, "ggtime")
        self.assertTrue(cfg.entry("mitchelloharawild/ggtime").own)
        self.assertFalse(cfg.entry("tidyverts/fable").own)

    def test_same_repo_twice_fails(self):
        with self.assertRaises(ConfigError):
            parse_hub(hub(packages={"ggtime": None, "mitchelloharawild/ggtime": None}))

    def test_unknown_settings_fail(self):
        for bad in (
            {"packages": {"ggtime": {"colour": "red"}}},
            {"packages": {"ggtime": {"lifecycle": "maturing"}}},
            {"packages": {"ggtime": {"categories": ["nope"]}}},
            {"packages": {"ggtime": {"group": "nope"}}},
            {"packages": {"ggtime": {"listed": "no"}}},
            {"groups": {"other": {"name": "Other"}}},
            {"groups": {"ts": {"name": "TS", "color": "teal"}}},
            {"redirects": {"a/b": "/x/"}},
            {"redirects": {"old": "http://insecure"}},
            {"extra": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_hub(hub(**bad))

    def test_ungrouped_is_other(self):
        cfg = parse_hub(hub(packages={"ggtime": None}))
        self.assertIsNone(cfg.entry("mitchelloharawild/ggtime").group)
        self.assertEqual(cfg.group(None).name, "Other")


if __name__ == "__main__":
    unittest.main()
