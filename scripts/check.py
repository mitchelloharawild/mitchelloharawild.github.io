#!/usr/bin/env python3
"""Check the listed packages' sites and decide whether the hub changed.

    python3 scripts/check.py [--no-fetch] [--config _quarto.yml]
        [--collected _build/collected.json] [--live _build/live.json]
        [--out-dir .]

Reads `_build/collected.json` and `_build/live.json` (from collect.py) and
writes, in --out-dir:

- `hub.json`: the collected state plus `sites`, the hub's commit, the date
  and the run URL (served at /hub.json, read back by the next run);
- `latest.json`: the newest CRAN releases in the listing, read by the home
  page of mitchelloharawild.com (not written when there are none);
- `robots.txt`: the hub's sitemap and each listed package site's
  `sitemap.xml` that answers 200;
- `outcome.json`: what report.py and the workflow need (`changed`,
  added/removed, site states, problems, the proposal, lint, notes, missing).

Site checks (_dev/building.md, "Checks and issues"): a HEAD that follows
redirects, three tries, a GET instead when the host answers HEAD with 405 or
501. State per site: a success sets `ok`; a failure moves `ok` to
`failed-once` and `failed-once` to `failing`. `--no-fetch` makes no HTTP
requests: every site keeps its previous state (or `ok`).

When GITHUB_OUTPUT is set, `changed=true|false` is written to it.

Exit status: 0 whenever outcome.json was written without `fatal` (failing
sites included). 1 for a mistake in `hub:` (ConfigError), an unreadable
collected.json, or a bug here; outcome.json then carries `fatal`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hubconfig import ConfigError, load_config  # noqa: E402

USER_AGENT = "pkg-hub-check/1 (+https://pkg.mitchelloharawild.com/)"
TIMEOUT = 20
TRIES = 3
DEFAULT_SITE_URL = "https://pkg.mitchelloharawild.com"
LATEST_MAX = 6


# --------------------------------------------------------------------------
# HTTP


class _KeepMethod(urllib.request.HTTPRedirectHandler):
    """Follow redirects without turning a HEAD into a GET."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.method = req.get_method()
        return new


_OPENER = urllib.request.build_opener(_KeepMethod())


def http_status(url: str, method: str = "HEAD", timeout: int = TIMEOUT) -> int:
    """The final HTTP status of `url` after redirects. Raises OSError for a
    network failure (timeouts, DNS, TLS)."""
    req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def check_url(url: str, tries: int = TRIES, status=None, sleep=time.sleep) -> tuple[bool, str]:
    """(answers 200, detail). HEAD, falling back to GET on 405/501; up to
    `tries` attempts with a short pause between them."""
    status = status or http_status
    detail = "not checked"
    for attempt in range(tries):
        if attempt:
            sleep(2 * attempt)
        try:
            code = status(url, "HEAD")
            if code in (405, 501):
                code = status(url, "GET")
        except (OSError, ValueError) as e:
            reason = getattr(e, "reason", None) or e
            detail = f"no answer ({reason})"
            continue
        if code == 200:
            return True, "HTTP 200"
        detail = f"HTTP {code}"
    return False, detail


# --------------------------------------------------------------------------
# State


def next_state(previous: str | None, ok: bool) -> str:
    """ok → failed-once → failing; the first success sets ok."""
    if ok:
        return "ok"
    if previous in ("failed-once", "failing"):
        return "failing"
    return "failed-once"


def previous_sites(live: dict | None) -> dict:
    sites = (live or {}).get("sites") if isinstance(live, dict) else None
    return sites if isinstance(sites, dict) else {}


def previous_site(live: dict | None, item: dict) -> dict | None:
    """The live state of a listing item's site: by repo, else (for a repo
    that moved) by package name through the live listing."""
    sites = previous_sites(live)
    repo = str(item.get("repo") or "").lower()
    if repo in sites:
        return sites[repo]
    for old in (live or {}).get("listing") or []:
        if isinstance(old, dict) and old.get("name") == item.get("name"):
            return sites.get(str(old.get("repo") or "").lower())
    return None


def check_sites(listing: list, live: dict | None, fetch: bool, checker=check_url) -> dict:
    """{lower repo: {name, url, state, detail}} for every listed package."""
    out = {}
    for item in listing:
        repo = str(item.get("repo") or "").lower()
        url = item.get("href")
        if not repo or not url:
            continue
        prev = previous_site(live, item) or {}
        prev_state = prev.get("state") if prev.get("state") in ("ok", "failed-once", "failing") else None
        if fetch:
            ok, detail = checker(url)
            state = next_state(prev_state, ok)
        else:
            state, detail = prev_state or "ok", "not checked (--no-fetch)"
        out[repo] = {"name": item.get("name"), "url": url, "state": state, "detail": detail}
    return out


def site_problems(sites: dict, run_url: str | None) -> list:
    problems = []
    for repo, s in sorted(sites.items()):
        if s["state"] != "failing":
            continue
        name = s.get("name") or repo
        run = f"[this run]({run_url})" if run_url else "a local run"
        body = "\n".join([
            f"The documentation site of **{name}** didn't answer 200 in two runs in a row.",
            "",
            f"- Repository: https://github.com/{repo}",
            f"- Site: {s['url']}",
            f"- Last result: {s.get('detail') or 'unknown'} ({run})",
            "",
            "The card keeps its link. Usual causes: GitHub Pages turned off, the "
            "pkgdown workflow failing, or the repo renamed.",
            "",
            "This issue is updated by each run while the site is failing and "
            "closed by the first run in which it answers again.",
        ])
        problems.append({"kind": "site-failing", "key": repo,
                         "title": f"{name}: documentation site isn't answering",
                         "body": body})
    return problems


# --------------------------------------------------------------------------
# latest.json


def latest_items(listing: list) -> list[dict]:
    """The newest CRAN releases, newest first. One malformed item makes the
    main site ignore the whole file, so those are left out."""
    items = []
    for item in listing:
        name, title, cran, released, href = (
            item.get(k) for k in ("name", "title", "cran", "cran-date", "href"))
        if not cran or not released:
            continue
        try:
            valid = (all(isinstance(v, str) and v.strip() for v in (name, title, cran, href))
                     and date.fromisoformat(released).isoformat() == released
                     and href.startswith("https://"))
        except (TypeError, ValueError):
            valid = False
        if not valid:
            print(f"latest.json: left out {name}: malformed fields", file=sys.stderr)
            continue
        items.append({"title": f"{name} {cran}", "subtitle": f"R package: {title}",
                      "date": released, "href": href})
    return sorted(items, key=lambda i: i["date"], reverse=True)[:LATEST_MAX]


# --------------------------------------------------------------------------
# robots.txt


def sitemap_url(href: str) -> str:
    return href.rstrip("/") + "/sitemap.xml"


def robots_txt(site_url: str, sitemaps: list[str]) -> str:
    lines = ["User-agent: *", "Allow: /", "",
             f"Sitemap: {site_url.rstrip('/')}/sitemap.xml"]
    seen = {lines[-1]}
    for url in sitemaps:
        line = f"Sitemap: {url}"
        if line not in seen:
            seen.add(line)
            lines.append(line)
    return "\n".join(lines) + "\n"


def package_sitemaps(listing: list, sites: dict, fetch: bool, previous_robots: str | None,
                     checker=check_url) -> list[str]:
    """The sitemap.xml of each listed site that answers 200, in listing order.
    Without fetching, the lines of the previous robots.txt that still belong
    to a listed package are kept."""
    if not fetch:
        kept = []
        old = set()
        for line in (previous_robots or "").splitlines():
            if line.lower().startswith("sitemap:"):
                old.add(line.split(":", 1)[1].strip())
        for item in listing:
            if item.get("href") and sitemap_url(item["href"]) in old:
                kept.append(sitemap_url(item["href"]))
        return kept
    out = []
    for item in listing:
        repo = str(item.get("repo") or "").lower()
        if not item.get("href") or (sites.get(repo) or {}).get("state") != "ok":
            continue
        url = sitemap_url(item["href"])
        ok, _ = checker(url, tries=2)
        if ok:
            out.append(url)
    return out


# --------------------------------------------------------------------------
# Lint that needs the network


def norm_url(url: str | None) -> str:
    return (url or "").strip().rstrip("/").lower()


def pkgdown_lint(listing: list, state: dict, sites: dict, lint: dict, fetch: bool,
                 checker=check_url) -> dict:
    """Add `_pkgdown.yml url doesn't answer 200` where collect didn't."""
    lint = {k: list(v) for k, v in (lint or {}).items()}
    repos = state.get("repos") or {}
    for item in listing:
        name = item.get("name")
        repo = str(item.get("repo") or "").lower()
        pkg = (repos.get(repo) or {}).get("package") or {}
        url = pkg.get("pkgdown_url")
        if not name or not url:
            continue
        msgs = lint.get(name, [])
        if any("_pkgdown.yml" in m and ("200" in m or "answer" in m) for m in msgs):
            continue
        if norm_url(url) == norm_url(item.get("href")):
            site = sites.get(repo) or {}
            if site.get("state", "ok") == "ok" or site.get("detail", "").startswith("not checked"):
                continue
            detail = site.get("detail")
        elif fetch:
            ok, detail = checker(url)
            if ok:
                continue
        else:
            continue
        lint.setdefault(name, []).append(
            f"_pkgdown.yml url {url} doesn't answer 200 ({detail})")
    return lint


def proposal_checks(proposal: dict, state: dict, fetch: bool, checker=check_url) -> dict:
    """Add to each proposed new package whether its docs link answered
    (`docs_check`) and a raw URL of its logo (`logo_url`), for the preview in
    the pull request."""
    proposal = json.loads(json.dumps(proposal or {}))
    proposal.setdefault("new", [])
    proposal.setdefault("moves", [])
    repos = state.get("repos") or {}
    for new in proposal["new"]:
        card = new.get("card") or {}
        href = card.get("href")
        if not href:
            new["docs_check"] = {"ok": False, "detail": "no docs link"}
        elif fetch:
            ok, detail = checker(href)
            new["docs_check"] = {"ok": ok, "detail": detail}
        else:
            new["docs_check"] = {"ok": None, "detail": "not checked (--no-fetch)"}
        r = repos.get(str(new.get("repo") or "").lower()) or {}
        logo = (r.get("package") or {}).get("logo")
        if isinstance(logo, dict) and logo.get("path") and not new.get("logo_url"):
            branch = r.get("default_branch") or "HEAD"
            full = r.get("full_name") or new.get("repo")
            new["logo_url"] = f"https://raw.githubusercontent.com/{full}/{branch}/{logo['path']}"
    return proposal


# --------------------------------------------------------------------------
# Change detection


def comparable(state: dict | None) -> dict | None:
    """What decides a redeploy: the listing, logo blob ids, CRAN status, site
    states and the hub's commit. Not the date or the run URL."""
    if not isinstance(state, dict) or not isinstance(state.get("listing"), list):
        return None
    repos = state.get("repos") or {}
    logos = {}
    for item in state["listing"]:
        repo = str(item.get("repo") or "").lower() if isinstance(item, dict) else ""
        logo = ((repos.get(repo) or {}).get("package") or {}).get("logo")
        logos[repo] = logo.get("oid") if isinstance(logo, dict) else None
    sites = {k: {"state": v.get("state"), "url": v.get("url")}
             for k, v in (state.get("sites") or {}).items() if isinstance(v, dict)}
    return {
        "listing": state["listing"],
        "logos": logos,
        "cran": state.get("cran") or {},
        "sites": sites,
        "hub_commit": state.get("hub_commit"),
    }


def is_changed(new_state: dict, live: dict | None) -> bool:
    old = comparable(live)
    return old is None or comparable(new_state) != old


# --------------------------------------------------------------------------
# Run metadata


def hub_commit(fallback: str | None = None) -> str | None:
    if os.environ.get("GITHUB_SHA"):
        return os.environ["GITHUB_SHA"]
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                             cwd=Path(__file__).resolve().parent.parent)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except OSError:
        pass
    return fallback


def run_url() -> str | None:
    env = os.environ
    if env.get("GITHUB_RUN_ID") and env.get("GITHUB_REPOSITORY"):
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        return f"{server}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    return None


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Assembly


def empty_outcome(fatal: str | None = None) -> dict:
    return {"fatal": fatal, "changed": False, "hub_commit": None, "run_url": run_url(),
            "added": [], "removed": [], "sites": {}, "problems": [],
            "proposal": {"new": [], "moves": []}, "lint": {}, "notes": [], "missing": []}


def assemble(collected: dict, live: dict | None, cfg, fetch: bool,
             previous_robots: str | None = None, checker=check_url,
             commit: str | None = None, url: str | None = None, date: str | None = None):
    """(hub.json, robots.txt text, outcome.json) from collect's output."""
    state = dict(collected.get("state") or {})
    listing = state.get("listing") or []
    sites = check_sites(listing, live, fetch, checker)

    hub = dict(state)
    hub["version"] = hub.get("version", 1)
    hub["hub_commit"] = commit or state.get("hub_commit")
    hub["date"] = date or now_iso()
    hub["run_url"] = url
    hub["sites"] = {k: {"state": v["state"], "url": v["url"]} for k, v in sites.items()}

    site_url = ((cfg.raw.get("website") or {}).get("site-url") if cfg else None) or DEFAULT_SITE_URL
    robots = robots_txt(site_url, package_sitemaps(listing, sites, fetch, previous_robots, checker))

    outcome = {
        "fatal": None,
        "changed": is_changed(hub, live if collected.get("live_ok", True) else None),
        "hub_commit": hub["hub_commit"],
        "run_url": url,
        "added": list(collected.get("added") or []),
        "removed": list(collected.get("removed") or []),
        "sites": sites,
        "problems": list(collected.get("problems") or []) + site_problems(sites, url),
        "proposal": proposal_checks(collected.get("proposal") or {}, state, fetch, checker),
        "lint": pkgdown_lint(listing, state, sites, collected.get("lint") or {}, fetch, checker),
        "notes": list(collected.get("notes") or []),
        "missing": list(collected.get("missing") or []),
    }
    return hub, robots, outcome


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def set_output(changed: bool) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="_quarto.yml", type=Path)
    ap.add_argument("--collected", default="_build/collected.json", type=Path)
    ap.add_argument("--live", default="_build/live.json", type=Path)
    ap.add_argument("--out-dir", default=".", type=Path)
    ap.add_argument("--no-fetch", action="store_true",
                    help="no HTTP checks: sites keep their previous state")
    args = ap.parse_args(argv)
    out = args.out_dir
    out.mkdir(parents=True, exist_ok=True)

    def fatal(msg: str) -> int:
        print(f"error: {msg}", file=sys.stderr)
        write_json(out / "outcome.json", empty_outcome(msg))
        set_output(False)
        return 1

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        return fatal(f"hub: settings in {args.config} are not valid:\n{e}")
    except (OSError, ValueError) as e:   # unreadable file, YAML syntax
        return fatal(f"can't read {args.config}: {e}")

    collected = load_json(args.collected)
    if not isinstance(collected, dict) or not isinstance(collected.get("state"), dict):
        return fatal(f"no readable {args.collected}: did collect.py run?")
    live = load_json(args.live)
    if not isinstance(live, dict):
        live = None

    try:
        prev_robots = (out / "robots.txt").read_text(encoding="utf-8")
    except OSError:
        prev_robots = None

    try:
        hub, robots, outcome = assemble(
            collected, live, cfg, fetch=not args.no_fetch, previous_robots=prev_robots,
            commit=hub_commit(), url=run_url())
    except Exception:  # a bug here: still leave an outcome for report.py
        return fatal("check.py failed:\n" + traceback.format_exc())

    write_json(out / "hub.json", hub)
    latest = latest_items(hub.get("listing") or [])
    if latest:
        write_json(out / "latest.json", {"version": 1, "items": latest})
    else:
        (out / "latest.json").unlink(missing_ok=True)
    (out / "robots.txt").write_text(robots, encoding="utf-8")
    write_json(out / "outcome.json", outcome)
    set_output(outcome["changed"])

    failing = [s["name"] for s in outcome["sites"].values() if s["state"] == "failing"]
    print(f"{len(outcome['sites'])} sites checked"
          f"{' (not fetched)' if args.no_fetch else ''}; "
          f"failing: {', '.join(failing) or 'none'}; changed: {outcome['changed']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
