#!/usr/bin/env python3
"""Write a redirect stub at `_site/<old>/index.html` for each `hub: redirects:` entry.

Run after `quarto render`:

    python3 scripts/stubs.py [--config _quarto.yml] [--site _site]

Each stub has a meta refresh, `rel=canonical` to the absolute new URL, a
visible link, and the analytics snippet (`_includes/analytics.html`), so
visits to old paths are still counted. A stub never overwrites a file, and a
reserved name (see _dev/configuration.md, "Paths, and who serves them") is
refused: either is a mistake in `hub: redirects:`, and the build fails.
"""

from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hubconfig import ConfigError, load_config  # noqa: E402

RESERVED = {"index.html", "404.html", "logos", "site_libs", "listings.json",
            "sitemap.xml", "robots.txt", "hub.json", "latest.json", "CNAME",
            "search.json", "theme", "hub.css"}


class StubError(Exception):
    """A stub can't be written; the build fails."""


def absolute(target: str, site_url: str) -> str:
    """Root-relative targets are resolved against `site-url`."""
    if target.startswith("https://"):
        return target
    if not site_url:
        raise StubError(f"redirect target {target!r} is root-relative but `website: site-url` isn't set")
    return urljoin(site_url.rstrip("/") + "/", target)


def stub_html(old: str, url: str, analytics: str) -> str:
    u = html.escape(url, quote=True)
    o = html.escape(old, quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Moved: {o}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="0; url={u}">
<link rel="canonical" href="{u}">
<meta name="robots" content="noindex">
{analytics.strip()}
</head>
<body>
<p>This page has moved to <a href="{u}">{u}</a>.</p>
</body>
</html>
"""


def write_stubs(redirects: dict[str, str], site: Path, site_url: str, analytics: str) -> list[Path]:
    planned = []
    for old, target in redirects.items():
        old = old.strip("/")
        if old in RESERVED or old.startswith("."):
            raise StubError(f"hub: redirects: `{old}` is a reserved name")
        path = site / old / "index.html"
        if path.exists():
            raise StubError(f"hub: redirects: `{old}`: {path} already exists, refusing to overwrite it")
        planned.append((path, stub_html(old, absolute(target, site_url), analytics)))
    written = []
    for path, text in planned:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="_quarto.yml")
    ap.add_argument("--site", default="_site")
    ap.add_argument("--analytics", default="_includes/analytics.html")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"stubs.py: {e}", file=sys.stderr)
        return 1
    site_url = str((cfg.raw.get("website") or {}).get("site-url") or "")
    analytics = Path(args.analytics).read_text(encoding="utf-8")
    site = Path(args.site)
    if not site.is_dir():
        print(f"stubs.py: {site}/ doesn't exist; run `quarto render` first", file=sys.stderr)
        return 1
    try:
        written = write_stubs(cfg.redirects, site, site_url, analytics)
    except StubError as e:
        print(f"stubs.py: {e}", file=sys.stderr)
        return 1
    for p in written:
        print(f"wrote {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
