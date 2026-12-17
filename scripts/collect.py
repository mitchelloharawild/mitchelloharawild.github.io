#!/usr/bin/env python3
"""Collect the hub's packages: state, discovery, metadata, CRAN status, logos.

    python3 scripts/collect.py                       # normal run (CI)
    python3 scripts/collect.py --refresh             # ignore the live state's cache
    python3 scripts/collect.py --no-maintainer-search
    python3 scripts/collect.py --fixture tests/fixtures/github.json

Writes `_data/packages.yml`, `logos/`, `_build/live.json` and
`_build/collected.json` (see the contract in _dev/ and the scratch
interfaces). Exits non-zero only for a mistake in `hub:` (ConfigError), when
GitHub's repo list can't be read and there is no live state to fall back
on, or for a bug.

Design: _dev/metadata.md, _dev/building.md ("State and change detection"),
_dev/configuration.md ("Which packages are listed").
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hubconfig import OWNER, OTHER_GROUP, Config, ConfigError, Entry, load_config  # noqa: E402
from hublib import parse as P  # noqa: E402
from hublib.net import FixtureNet, LiveNet, Net, RecordingNet  # noqa: E402

DOMAIN = "pkg.mitchelloharawild.com"
SITE = f"https://{DOMAIN}"
LIVE_STATE_URL = f"{SITE}/hub.json"
PAGES_HOST = f"https://{OWNER}.github.io"
CRAN_UNIVERSE = "https://cran.r-universe.dev"
ALL_UNIVERSES = "https://r-universe.dev"
CRAN_PAGE = "https://cran.r-project.org/web/packages/{}/"
CRAN_URL = "https://cran.r-project.org/package={}"
STATE_VERSION = 1
LOGO_CAP = 500 * 1024
GRAPHQL_BATCH = 10
OTHER_ORDER = 99
TEMPLATE_TITLE = "What the Package Does"

# Repo fields from REST that can change without a push: read every run,
# recorded in the state only as a fallback for a REST call that fails.
VOLATILE = ("topics", "archived", "has_pages", "fork", "private", "description", "homepage")


class Fatal(Exception):
    """No usable input at all (not a bug, not ConfigError)."""


# ====================================================================== state


def load_live(net: Net) -> dict | None:
    r = net.get(LIVE_STATE_URL)
    if not r.ok:
        return None
    try:
        live = r.json()
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(live, dict) or live.get("version") != STATE_VERSION or not isinstance(live.get("repos"), dict):
        return None
    return live


def hub_commit(root: Path) -> str:
    try:
        p = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
        return p.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


def run_url() -> str | None:
    s, r, i = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{s}/{r}/actions/runs/{i}" if s and r and i else None


def rest_from_state(st: dict) -> dict:
    """A REST-like repo record rebuilt from a state entry (fallback only)."""
    rest = {k: st.get(k) for k in VOLATILE}
    rest.update(full_name=st["full_name"], pushed_at=st.get("pushed_at"),
                default_branch=st.get("default_branch"),
                html_url=f"https://github.com/{st['full_name']}")
    rest["topics"] = rest.get("topics") or []
    return rest


# ====================================================================== REST


def resolve_repos(net: Net, cfg: Config, live_repos: dict, notes: list[str]):
    """Own repo list and every entry's repo, by REST.

    Returns (own, entry_repo, candidates):
      own: lowercase full_name -> REST record, for your own repos;
      entry_repo: lowercase entry repo -> REST record of where it is now, or
                  None when gone (404, private);
      candidates: lowercase current full_name -> REST record, for every repo
                  to read (own non-fork non-archived public, plus entries).
    """
    try:
        own_list = net.rest_pages(f"/users/{OWNER}/repos?per_page=100&type=owner")
        own = {r["full_name"].lower(): r for r in own_list}
    except RuntimeError as e:
        if not live_repos:
            raise Fatal(f"Couldn't list {OWNER}'s repos and there is no live state: {e}")
        notes.append(f"GitHub's repo list didn't answer ({e}); used the live state's repos.")
        own = {k: rest_from_state(v) for k, v in live_repos.items() if k.split("/")[0] == OWNER.lower()}

    entry_repo: dict[str, dict | None] = {}
    for key_l, e in cfg.entries.items():
        if key_l in own:
            entry_repo[key_l] = own[key_l]
            continue
        status, data = net.rest(f"/repos/{e.repo}")
        if status == 200 and isinstance(data, dict) and data.get("full_name"):
            entry_repo[key_l] = None if data.get("private") else data
            if data.get("private"):
                notes.append(f"`{e.key}`: the repo is private; left out.")
        elif status in (404, 403, 451):
            entry_repo[key_l] = None
            if e.listed:
                notes.append(f"`{e.key}`: the repo is gone (HTTP {status}); left out. Its entry is unused.")
        else:
            prev = live_repos.get(key_l) or next(
                (v for v in live_repos.values() if v.get("entry") == key_l), None)
            if prev:
                entry_repo[key_l] = rest_from_state(prev)
                notes.append(f"`{e.key}`: GitHub didn't answer (HTTP {status}); kept its last known state.")
            else:
                entry_repo[key_l] = None
                notes.append(f"`{e.key}`: GitHub didn't answer (HTTP {status}) and there is no earlier state; left out this run.")

    cands: dict[str, dict] = {}
    for k, r in own.items():
        if not r.get("fork") and not r.get("archived") and not r.get("private"):
            cands[k] = r
    for key_l, r in entry_repo.items():
        if r is not None:
            cands[r["full_name"].lower()] = r
    return own, entry_repo, cands


# ====================================================================== GraphQL


def _repo_query(alias: str, full_name: str, branch: str) -> str:
    owner, name = full_name.split("/", 1)

    def obj(a, path, sel):
        return f"{a}: object(expression: {json.dumps(branch + ':' + path)}) {{ {sel} }}"

    blob = "... on Blob { text }"
    tree = "... on Tree { entries { name type oid object { ... on Blob { byteSize } } } }"
    return (
        f"{alias}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
        "  nameWithOwner\n"
        "  defaultBranchRef { name target { ... on Commit { committedDate } } }\n"
        f"  {obj('desc', 'DESCRIPTION', blob)}\n"
        f"  {obj('pkgdown', '_pkgdown.yml', blob)}\n"
        f"  {obj('pkgdown2', 'pkgdown/_pkgdown.yml', blob)}\n"
        f"  {obj('readme', 'README.md', blob)}\n"
        f"  {obj('readmeRmd', 'README.Rmd', blob)}\n"
        f"  {obj('root', '', tree)}\n"
        f"  {obj('figures', 'man/figures', tree)}\n"
        f"  {obj('hex', 'hex', tree)}\n"
        "}"
    )


def graphql_read(net: Net, repos: list[dict]) -> tuple[dict, set, int]:
    """Read the repos' files. Returns ({key: node}, failed keys, cost).

    Batches of GRAPHQL_BATCH repos; a batch with no answer (GitHub gives a
    502 when a query takes too long) is split in half and retried."""
    nodes, failed, cost = {}, set(), 0
    work = [repos[i:i + GRAPHQL_BATCH] for i in range(0, len(repos), GRAPHQL_BATCH)]
    while work:
        batch = work.pop(0)
        aliases = {f"r{j}": r["full_name"].lower() for j, r in enumerate(batch)}
        parts = [_repo_query(a, r["full_name"], r.get("default_branch") or "HEAD")
                 for a, r in zip(aliases, batch)]
        query = "query {\n" + "\n".join(parts) + "\nrateLimit { cost remaining }\n}"
        try:
            body = net.graphql(query)
        except RuntimeError:
            if len(batch) > 1:
                half = len(batch) // 2
                work[:0] = [batch[:half], batch[half:]]
            else:
                failed.update(aliases.values())
            continue
        data = body.get("data") or {}
        cost += ((data.get("rateLimit") or {}).get("cost") or 0)
        bad = set()
        for err in body.get("errors") or []:
            path = err.get("path") or []
            if path and path[0] in aliases:
                bad.add(path[0])
            elif not path:
                bad.update(aliases)      # an error not tied to one repo: trust none
        for a, key in aliases.items():
            node = data.get(a)
            if a in bad or not isinstance(node, dict):
                failed.add(key)
            else:
                nodes[key] = node
    return nodes, failed, cost


def _blob(node: dict, alias: str) -> str | None:
    o = node.get(alias)
    return o.get("text") if isinstance(o, dict) else None


def _tree(node: dict, alias: str) -> dict[str, dict]:
    o = node.get(alias)
    if not isinstance(o, dict):
        return {}
    return {e["name"]: e for e in o.get("entries") or [] if e.get("type") == "blob"}


def choose_logo(name: str, root: dict, figures: dict, hexdir: dict) -> tuple[dict | None, list[dict]]:
    """First logo candidate that exists and is at most LOGO_CAP bytes.
    Returns (logo, skipped-over-cap)."""
    cands = [
        ("man/figures/logo.svg", figures, "logo.svg", "svg"),
        ("logo.svg", root, "logo.svg", "svg"),
        (f"hex/{name}.svg", hexdir, f"{name}.svg", "svg"),
        ("man/figures/logo.png", figures, "logo.png", "png"),
        ("logo.png", root, "logo.png", "png"),
        (f"hex/{name}.png", hexdir, f"{name}.png", "png"),
    ]
    skipped = []
    for path, tree, fname, ext in cands:
        e = tree.get(fname)
        if not e:
            continue
        size = ((e.get("object") or {}).get("byteSize")) or 0
        if size > LOGO_CAP:
            skipped.append({"path": path, "size": size})
            continue
        return {"path": path, "oid": e.get("oid"), "ext": ext, "size": size}, skipped
    return None, skipped


def analyse(node: dict, rest: dict) -> dict:
    """A GraphQL repo node → its state entry (without the docs link)."""
    st = {
        "full_name": rest["full_name"],
        "pushed_at": rest.get("pushed_at"),
        "default_branch": rest.get("default_branch"),
    }
    st.update({k: rest.get(k) for k in VOLATILE})
    root = _tree(node, "root")
    text = _blob(node, "desc")
    if text is None:
        st.update(kind="not-package", reason="no `DESCRIPTION` file at the root of its default branch")
        return st
    d = P.parse_dcf(text)
    name, title, version = (P.collapse(d.get(f)) for f in ("Package", "Title", "Version"))
    if not (name and title and version):
        missing = [f for f, v in (("Package", name), ("Title", title), ("Version", version)) if not v]
        st.update(kind="not-package", reason=f"`DESCRIPTION` has no {', '.join(f'`{m}`' for m in missing)}")
        return st
    if "NAMESPACE" not in root:
        st.update(kind="not-package", reason="no `NAMESPACE` file at the root (a `DESCRIPTION` for dependencies only?)")
        return st

    paras = P.paragraphs(d.get("Description"))
    pk = {
        "name": name,
        "title": title,
        "description_html": P.linkify(paras[0]) if paras else None,
        "version": version,
        "urls": P.split_urls(d.get("URL")),
        "bug_reports": P.collapse(d.get("BugReports")) or None,
        "pkgdown_file": None,
        "pkgdown_url": None,
        "pkgdown_error": None,
        "readme_lifecycle": None,
        "logo": None,
        "logos_skipped": [],
        "committed_date": None,
        "has_namespace": True,
        "href": None,
        "href_from": None,
        "pkgdown_status": None,
        "lint": [],
    }
    for alias, path in (("pkgdown", "_pkgdown.yml"), ("pkgdown2", "pkgdown/_pkgdown.yml")):
        t = _blob(node, alias)
        if t is not None:
            pk["pkgdown_file"] = path
            try:
                doc = yaml.safe_load(t)
                url = doc.get("url") if isinstance(doc, dict) else None
                pk["pkgdown_url"] = url.strip() if isinstance(url, str) and url.strip() else None
            except yaml.YAMLError as e:
                pk["pkgdown_error"] = str(e).splitlines()[0]
            break
    readme = _blob(node, "readme")
    if readme is None:
        readme = _blob(node, "readmeRmd")
    pk["readme_lifecycle"] = P.readme_lifecycle(readme)
    pk["logo"], pk["logos_skipped"] = choose_logo(name, root, _tree(node, "figures"), _tree(node, "hex"))
    br = node.get("defaultBranchRef") or {}
    pk["committed_date"] = ((br.get("target") or {}).get("committedDate"))
    st["kind"] = "package"          # until resolve_href says there's no site
    st["package"] = pk
    return st


# ====================================================================== docs link


def pages_url(net: Net, repo_name: str) -> str | None:
    """Where GitHub serves a repo's Pages site: the `Location` of
    `HEAD https://<owner>.github.io/<repo>/`. GitHub answers this for any
    path (even repos with no Pages), so the caller still checks for a 200."""
    r = net.head(f"{PAGES_HOST}/{repo_name}/", follow=False)
    loc = r.headers.get("location") if r.status in (301, 302, 307, 308) else None
    if r.status == 200:
        return f"{PAGES_HOST}/{repo_name}/"
    if not loc:
        return None
    loc = urllib.parse.urljoin(f"{PAGES_HOST}/{repo_name}/", loc)
    if loc.startswith("http://"):
        loc = "https://" + loc[len("http://"):]
    return loc


def resolve_href(net: Net, st: dict) -> None:
    """Docs link: `_pkgdown.yml` url, then the first non-GitHub `URL`, then
    (own repos with Pages) the Pages URL; the first that answers 200. Sets
    package.href/href_from/pkgdown_status and the state's kind."""
    pk = st["package"]
    owner, repo = st["full_name"].split("/", 1)
    cands = []
    if pk.get("pkgdown_url"):
        cands.append(("pkgdown", pk["pkgdown_url"]))
    first = next((u for u in pk.get("urls") or []
                  if u.lower().startswith(("http://", "https://")) and not P.is_github_url(u)), None)
    if first:
        cands.append(("URL", first))
    pk["href"] = pk["href_from"] = None
    pk["pkgdown_status"] = None
    tried = set()
    for src, url in cands:
        if url in tried:
            continue
        tried.add(url)
        ok, detail = net.answers_200(url)
        if src == "pkgdown":
            pk["pkgdown_status"] = detail
        if ok:
            pk["href"], pk["href_from"] = url, src
            break
    if pk["href"] is None and owner.lower() == OWNER.lower() and st.get("has_pages"):
        url = pages_url(net, repo)
        if url and url not in tried:
            ok, _ = net.answers_200(url)
            if ok:
                pk["href"], pk["href_from"] = url, "pages"
    st["kind"] = "package" if pk["href"] else "no-site"


# ====================================================================== CRAN and r-universe


def _search(net: Net, base: str, email: str) -> list[dict] | None:
    # r-universe search by maintainer. ASSUMED answer shape (never exercised
    # during development, to keep the address off the network): a JSON
    # object {"results": [{Package, Version, Maintainer, URL, BugReports,
    # _user, Date/Publication, ...}], "total": ..., ...}. Confirm on the
    # first CI run.
    q = urllib.parse.quote(f"maintainer:{email}", safe=":@")
    r = net.get(f"{base}/api/search?q={q}&limit=1000")
    if not r.ok:
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    res = body.get("results") if isinstance(body, dict) else body
    return res if isinstance(res, list) else None


def _release(rec: dict) -> dict:
    return {"status": "release", "version": P.collapse(rec.get("Version")),
            "date": (rec.get("Date/Publication") or "")[:10] or None, "archived_date": None}


def _names_any(rec: dict, repos: list[str]) -> bool:
    txt = f"{rec.get('URL') or ''} {rec.get('BugReports') or ''}"
    return any(P.names_repo(txt, r) for r in repos)


def cran_lookup(net: Net, cards: dict[str, list[str]], live_cran: dict, *, search: bool,
                email: str, notes: list[str]) -> dict[str, dict]:
    """CRAN status for each package name in `cards` (name -> repo full
    names it may name). Returns {name: record}; a name absent from the result
    has no known status this run."""
    out: dict[str, dict] = {}
    found: dict[str, dict] = {}
    outage = False
    if search:
        res = _search(net, CRAN_UNIVERSE, email)
        if res is None:
            outage = True
        else:
            for rec in res:
                if rec.get("Package") in cards and rec.get("Version"):
                    found[rec["Package"]] = rec
    if outage:
        notes.append("r-universe's CRAN search didn't answer: kept the live CRAN status.")
        for n in cards:
            if n in live_cran:
                out[n] = live_cran[n]
        return out

    to_archive_check = []
    for name, repos in cards.items():
        if name in found:
            rec = found[name]
            if not rec.get("Date/Publication"):
                # The search may not return every field; ask for the package.
                r = net.get(f"{CRAN_UNIVERSE}/api/packages/{urllib.parse.quote(name)}")
                if r.ok:
                    rec = r.json()
            out[name] = _release(rec)
            continue
        r = net.get(f"{CRAN_UNIVERSE}/api/packages/{urllib.parse.quote(name)}")
        if r.status == 200:
            try:
                rec = r.json()
            except ValueError:
                rec = {}
            if _names_any(rec, repos):
                out[name] = _release(rec)
            else:
                out[name] = {"status": "never", "version": None, "date": None, "archived_date": None,
                             "other": True}
                notes.append(f"`{name}`: a CRAN package of that name doesn't name `{repos[0]}` in its "
                             "`URL` or `BugReports`; no CRAN badge.")
        elif r.status == 404:
            to_archive_check.append(name)
        else:
            if name in live_cran:
                out[name] = live_cran[name]
            notes.append(f"`{name}`: r-universe didn't answer (HTTP {r.status}); kept the live CRAN status.")

    for name in to_archive_check:
        prev = live_cran.get(name)
        if prev and prev.get("status") in ("archived", "never") and not prev.get("other"):
            out[name] = prev
            continue
        r = net.get(CRAN_PAGE.format(urllib.parse.quote(name)))
        if r.status == 404:
            out[name] = {"status": "never", "version": None, "date": None, "archived_date": None}
        elif r.status == 200 and "removed from the CRAN repository" in r.text():
            m = re.search(r"Archived on (\d{4}-\d{2}-\d{2})", r.text())
            out[name] = {"status": "archived", "version": None, "date": None,
                         "archived_date": m.group(1) if m else None}
            notes.append(f"`{name}`: archived on CRAN{' on ' + m.group(1) if m else ''} "
                         "(matched by name only: check it is this package).")
        elif r.status == 200:
            # On CRAN but not (yet) on r-universe: no badge, and not
            # remembered, so it is looked up again next run.
            notes.append(f"`{name}`: CRAN has a page for it but r-universe doesn't; no CRAN badge this run.")
        else:
            if prev:
                out[name] = prev
            notes.append(f"`{name}`: CRAN didn't answer (HTTP {r.status}); will look it up next run.")
    return out


def _pick_universe(recs: list[dict], full_name: str) -> str | None:
    recs = [r for r in recs if r.get("_user") and r["_user"] != "cran"]
    if not recs:
        return None
    owner = full_name.split("/")[0].lower()

    def rank(r):
        remote = r.get("RemoteUrl") or r.get("_upstream") or ""
        return (not P.names_repo(remote, full_name), r["_user"].lower() != owner,
                r["_user"].lower() != OWNER.lower(), r["_user"].lower())
    return sorted(recs, key=rank)[0]["_user"]


def universe_lookup(net: Net, cards: dict[str, str], *, search: bool, email: str,
                    excluded: set[str], proposed: set[str], live_listing: list[dict],
                    notes: list[str]) -> tuple[dict[str, str], list[dict]]:
    """r-universe for each card (name -> current full_name). Returns
    ({name: universe}, missing)."""
    by_name: dict[str, list[dict]] = {}
    ok = True
    if search:
        res = _search(net, ALL_UNIVERSES, email)
        if res is None:
            ok = False
        else:
            for rec in res:
                if rec.get("Package"):
                    by_name.setdefault(rec["Package"], []).append(rec)
    else:
        owners = sorted({OWNER} | {fn.split("/")[0] for fn in cards.values()}, key=str.lower)
        for o in owners:
            r = net.get(f"https://{o.lower()}.r-universe.dev/api/packages")
            if r.status == 404:
                continue
            try:
                pkgs = r.json() if r.ok else None
            except ValueError:
                pkgs = None
            if not isinstance(pkgs, list):
                ok = False
                continue
            for rec in pkgs:
                if rec.get("Package"):
                    rec.setdefault("_user", o)
                    by_name.setdefault(rec["Package"], []).append(rec)
    universes = {}
    for name, fn in cards.items():
        recs = by_name.get(name, [])
        if not search:          # owners' universes: only if the entry is this repo
            recs = [r for r in recs if P.names_repo(r.get("RemoteUrl") or "", fn)]
        u = _pick_universe(recs, fn)
        if u:
            universes[name] = u
    if not ok:
        notes.append("r-universe didn't answer for every universe: kept the live r-universe links where missing.")
        live_u = {c["name"]: c.get("universe") for c in live_listing if c.get("universe")}
        for name in cards:
            if name not in universes and name in live_u:
                universes[name] = live_u[name]
    missing = []
    if search and ok:
        for name in sorted(by_name, key=str.lower):
            if name in cards or name in excluded or name in proposed:
                continue
            u = _pick_universe(by_name[name], "")
            if u:
                missing.append({"package": name, "universe": u})
    elif not search:
        notes.append("Maintainer search skipped (`--no-maintainer-search`): CRAN status from per-package "
                     "lookups, r-universe from the owners' universes; packages missing from the listing "
                     "weren't checked.")
    return universes, missing


# ====================================================================== mapping


def lifecycle_of(entry: Entry | None, pk: dict, cran: dict | None) -> str:
    if entry and entry.lifecycle:
        return entry.lifecycle
    stage = P.map_stage(pk.get("readme_lifecycle"))
    if stage:
        return stage
    if cran and cran.get("status") in ("release", "archived"):
        return "stable"
    return "experimental"


def categories_of(entry: Entry | None, topics: list[str], cfg: Config) -> list[str]:
    keys = entry.categories if entry and entry.categories is not None else [t for t in topics if t in cfg.categories]
    return [cfg.categories[k] for k in cfg.categories if k in keys]


def _norm_url(u: str) -> str:
    u = u.strip().lower()
    for p in ("https://", "http://"):
        if u.startswith(p):
            u = u[len(p):]
    return u.rstrip("/")


def package_lint(pk: dict, full_name: str, kind: str) -> list[str]:
    out = []
    urls = pk.get("urls") or []
    url_text = " ".join(urls)
    if kind == "no-site":
        out.append("no website answers 200: the card links to the repo")
    elif pk.get("href") and _norm_url(pk["href"]) not in {_norm_url(u) for u in urls}:
        out.append(f"`URL` in DESCRIPTION doesn't include the package's site ({pk['href']})")
    if not P.names_repo(url_text, full_name):
        out.append(f"`URL` in DESCRIPTION doesn't include the repo (https://github.com/{full_name})")
    for u in urls + [pk.get("bug_reports") or "", pk.get("pkgdown_url") or ""]:
        if u.lower().startswith("http://"):
            out.append(f"a URL uses http://: {u}")
    if not pk.get("bug_reports"):
        out.append("no `BugReports` in DESCRIPTION")
    if not pk.get("pkgdown_file"):
        out.append("no `_pkgdown.yml`")
    elif pk.get("pkgdown_error"):
        out.append(f"`{pk['pkgdown_file']}` doesn't parse: {pk['pkgdown_error']}")
    elif not pk.get("pkgdown_url"):
        out.append(f"`{pk['pkgdown_file']}` has no `url`")
    elif pk.get("pkgdown_status") and pk["pkgdown_status"] != "HTTP 200":
        out.append(f"`{pk['pkgdown_file']}` `url` ({pk['pkgdown_url']}) doesn't answer 200 ({pk['pkgdown_status']})")
    for s in pk.get("logos_skipped") or []:
        out.append(f"logo `{s['path']}` is over 500 KB ({s['size'] // 1024} KB), skipped")
    if not pk.get("logo"):
        out.append("no logo" if not pk.get("logos_skipped") else "no logo under 500 KB")
    st = pk.get("readme_lifecycle")
    if st and not P.map_stage(st):
        out.append(f"README lifecycle badge has an unknown stage `{st}`")
    if TEMPLATE_TITLE.lower() in (pk.get("title") or "").lower():
        out.append("`Title` is still the template's (\"What the Package Does\")")
    return out


def make_card(st: dict, rest: dict, entry: Entry | None, cfg: Config, cran: dict | None,
              universe: str | None, image: str | None) -> dict:
    pk = st["package"]
    full_name = rest["full_name"]
    owner = full_name.split("/")[0]
    source = f"https://github.com/{full_name}"
    desc = pk.get("description_html") or html.escape(P.collapse(rest.get("description")), quote=True)
    c: dict = {"name": pk["name"], "repo": full_name, "title": pk["title"],
               "description": desc, "version": pk["version"]}
    if cran and cran.get("status") == "release":
        c["cran"] = cran["version"]
        if cran.get("date"):
            c["cran-date"] = cran["date"]
    if cran and cran.get("status") == "archived":
        c["cran-archived"] = True
        if cran.get("archived_date"):
            c["cran-archived-date"] = cran["archived_date"]
    if "cran" in c or "cran-archived" in c:
        c["cran-url"] = CRAN_URL.format(pk["name"])
    c["href"] = pk.get("href") or source
    c["source"] = source
    br = pk.get("bug_reports")
    c["issues"] = br if br and br.lower().startswith(("http://", "https://")) else f"{source}/issues"
    if universe:
        c["universe"] = universe
        c["universe-url"] = f"https://{universe}.r-universe.dev/{pk['name']}"
    if image:
        c["image"] = image
        c["image-alt"] = f"{pk['name']} hex logo"
    c["categories"] = categories_of(entry, rest.get("topics") or [], cfg)
    c["lifecycle"] = lifecycle_of(entry, pk, cran)
    c["archived"] = bool(rest.get("archived"))
    if owner.lower() != OWNER.lower():
        c["owner"] = owner
    g = cfg.group(entry.group if entry else None)
    c["group"] = g.id
    c["group-name"] = g.name
    c["group-blurb"] = g.blurb
    c["group-color"] = g.color
    ids = [x.id for x in cfg.groups]
    c["group-order"] = ids.index(g.id) + 1 if g.id in ids else OTHER_ORDER
    if pk.get("committed_date"):
        c["updated"] = pk["committed_date"][:10]
    return c


def sort_cards(cards: list[dict], position: dict[str, int] | None = None) -> list[dict]:
    """Sections in `hub: groups:` order; within one, the order of the entries
    under `hub: packages:`, then packages without an entry by name."""
    position = position or {}
    last = len(position)
    return sorted(cards, key=lambda c: (c["group-order"], position.get(c["name"], last),
                                        c["name"].lower(), c["name"]))


# ====================================================================== logos


def raw_url(full_name: str, branch: str | None, path: str) -> str:
    return f"https://raw.githubusercontent.com/{full_name}/{urllib.parse.quote(branch or 'HEAD')}/{path}"


def fetch_logo(net: Net, st: dict, fresh: bool, live_ok: bool) -> bytes | None:
    pk = st["package"]
    logo = pk["logo"]
    if not fresh and live_ok:
        r = net.get(f"{SITE}/logos/{pk['name']}.{logo['ext']}")
        if r.ok and r.body:
            return r.body
    r = net.get(raw_url(st["full_name"], st.get("default_branch"), logo["path"]))
    return r.body if r.ok and r.body else None


# ====================================================================== main


def collect(net: Net, cfg: Config, root: Path, *, refresh: bool = False, search: bool = True,
            commit: str | None = None) -> dict:
    notes: list[str] = []
    commit = commit or hub_commit(root)
    live = load_live(net)
    live_ok = live is not None
    cache = live if (live_ok and not refresh) else None
    live_repos = (cache or {}).get("repos") or {}
    live_cran = (cache or {}).get("cran") or {}
    live_listing = (live or {}).get("listing") or []
    if not live_ok:
        notes.append("No live `hub.json` (or it didn't parse): every repo read, nothing cached.")
    elif refresh:
        notes.append("`--refresh`: the live state's cache was ignored.")

    own, entry_repo, cands = resolve_repos(net, cfg, live_repos, notes)

    # entry for each candidate (by where its entry's repo is now)
    entry_of: dict[str, Entry] = {}
    for key_l, r in entry_repo.items():
        if r is not None:
            k = r["full_name"].lower()
            if k in entry_of:
                notes.append(f"`{cfg.entries[key_l].key}` and `{entry_of[k].key}` are the same repo now; "
                             f"`{entry_of[k].key}` is used.")
                continue
            entry_of[k] = cfg.entries[key_l]

    # ---- change detection
    read_all = cache is None or cache.get("hub_commit") != commit
    to_read = []
    for k, r in cands.items():
        prev = live_repos.get(k)
        if read_all or prev is None or prev.get("pushed_at") != r.get("pushed_at") \
                or prev.get("default_branch") != r.get("default_branch"):
            to_read.append(r)
    nodes, failed, cost = graphql_read(net, to_read) if to_read else ({}, set(), 0)
    if to_read:
        notes.append(f"GraphQL: read {len(to_read)} repo(s)"
                     f"{' (all: ' + ('no live state' if cache is None else 'the hub changed') + ')' if read_all else ''}"
                     f", cost {cost}; {len(failed)} failed.")
    else:
        notes.append("GraphQL: nothing changed, no query.")

    repos_state: dict[str, dict] = {}
    fresh: set[str] = set()
    for k, rest in cands.items():
        prev = live_repos.get(k)
        if k in nodes:
            st = analyse(nodes[k], rest)
            fresh.add(k)
        elif any(r["full_name"].lower() == k for r in to_read):
            if prev is None:
                notes.append(f"`{rest['full_name']}`: couldn't be read and there is no earlier state; "
                             "left out this run.")
                continue
            st = json.loads(json.dumps(prev))       # old pushed_at: read again next run
            notes.append(f"`{rest['full_name']}`: couldn't be read; kept its last state.")
        else:
            st = json.loads(json.dumps(prev))
        st["full_name"] = rest["full_name"]
        had_pages = st.get("has_pages")
        st.update({k2: rest.get(k2) for k2 in VOLATILE})
        if k in entry_of:
            st["entry"] = entry_of[k].repo.lower()
        if st.get("kind") in ("package", "no-site") and (
                k in fresh or st.get("kind") == "no-site" or had_pages != st.get("has_pages")):
            resolve_href(net, st)
        if st.get("kind") in ("package", "no-site"):
            st["package"]["lint"] = package_lint(st["package"], st["full_name"], st["kind"])
        repos_state[k] = st

    # ---- listed, problems, discovery
    problems: list[dict] = []
    listed: list[str] = []          # candidate keys, config order
    excluded_names: set[str] = set()
    for key_l, e in cfg.entries.items():
        r = entry_repo.get(key_l)
        if r is None:
            if not e.listed:
                excluded_names.add(e.repo.split("/")[1])
            continue
        k = r["full_name"].lower()
        if entry_of.get(k) is not e:
            continue
        st = repos_state.get(k)
        if not e.listed:
            excluded_names.add(e.repo.split("/")[1])
            if st and st.get("package"):
                excluded_names.add(st["package"]["name"])
            continue
        if st is None:
            continue
        if st.get("kind") == "not-package":
            problems.append({
                "kind": "not-a-package", "key": e.repo.lower(),
                "title": f"`{e.key}` is not an R package",
                "body": (f"The entry `{e.key}` under `hub: packages:` points at "
                         f"[{r['full_name']}](https://github.com/{r['full_name']}), which isn't an R package: "
                         f"{st.get('reason', 'no package DESCRIPTION and NAMESPACE')}. It is left out of the listing.\n\n"
                         "Fix the repo, or remove the entry (or set `listed: false`)."),
            })
            continue
        listed.append(k)

    # duplicate Package names: your own account wins, then config order
    by_name: dict[str, list[str]] = {}
    for k in listed:
        by_name.setdefault(repos_state[k]["package"]["name"], []).append(k)
    for name, ks in by_name.items():
        if len(ks) < 2:
            continue
        ks_sorted = sorted(ks, key=lambda k: (k.split("/")[0] != OWNER.lower(), listed.index(k)))
        win, losers = ks_sorted[0], ks_sorted[1:]
        for k in losers:
            listed.remove(k)
        problems.append({
            "kind": "duplicate-name", "key": name,
            "title": f"Two listed packages are called `{name}`",
            "body": (f"These listed repos have `Package: {name}`: "
                     + ", ".join(f"[{repos_state[k]['full_name']}](https://github.com/{repos_state[k]['full_name']})" for k in ks_sorted)
                     + f".\n\nOnly `{repos_state[win]['full_name']}` is listed. Remove the other entries, "
                       "or set `listed: false` on them."),
        })

    discovered = []
    for k, st in repos_state.items():
        if k.split("/")[0] != OWNER.lower() or st.get("fork") or st.get("archived") or st.get("private"):
            continue
        if st.get("kind") != "package":
            continue
        if k in entry_of or cfg.entry(st["full_name"]):
            continue
        discovered.append(k)
    discovered.sort()
    for key_l, e in cfg.entries.items():
        if not e.listed and e.own:
            r = entry_repo.get(key_l)
            st = repos_state.get(r["full_name"].lower()) if r else None
            if not st or st.get("kind") != "package":
                notes.append(f"`{e.key}` has `listed: false` but isn't discovered (harmless).")

    # ---- CRAN and universes for every card (listed and proposed)
    card_keys = listed + discovered
    names_repos = {}
    for k in card_keys:
        st = repos_state[k]
        repos = [st["full_name"]]
        if st.get("entry") and st["entry"] != k:
            repos.append(cfg.entries[st["entry"]].repo)
        names_repos[st["package"]["name"]] = repos
    cran = cran_lookup(net, names_repos, live_cran, search=search, email=cfg.maintainer, notes=notes)
    universes, missing = universe_lookup(
        net, {repos_state[k]["package"]["name"]: repos_state[k]["full_name"] for k in card_keys},
        search=search, email=cfg.maintainer, excluded=excluded_names,
        proposed={repos_state[k]["package"]["name"] for k in discovered},
        live_listing=live_listing, notes=notes)

    # ---- logos (listed only are written; proposals carry a raw URL)
    logos_dir = root / "logos"
    if logos_dir.exists():
        shutil.rmtree(logos_dir)
    logos_dir.mkdir(parents=True)
    cards = []
    position: dict[str, int] = {}
    keys = list(cfg.entries)
    lint: dict[str, list[str]] = {}
    for k in listed:
        st = repos_state[k]
        pk = st["package"]
        image = None
        if pk.get("logo"):
            data = fetch_logo(net, st, k in fresh, live_ok)
            if data:
                image = f"logos/{pk['name']}.{pk['logo']['ext']}"
                (root / image).write_bytes(data)
            else:
                notes.append(f"`{pk['name']}`: logo `{pk['logo']['path']}` couldn't be downloaded; plain card this run.")
        entry = entry_of.get(k)
        card = make_card(st, cands[k], entry, cfg, cran.get(pk["name"]), universes.get(pk["name"]), image)
        cards.append(card)
        if entry:
            position[card["name"]] = keys.index(entry.repo.lower()) if entry.repo.lower() in keys else len(keys)
        msgs = list(pk.get("lint") or [])
        if not entry or not entry.group:
            msgs.append("no `group` under `hub: packages:`: listed under \"Other\"")
        if msgs:
            lint[pk["name"]] = msgs
    cards = sort_cards(cards, position)

    proposal_new = []
    for k in discovered:
        st = repos_state[k]
        pk = st["package"]
        card = make_card(st, cands[k], None, cfg, cran.get(pk["name"]), universes.get(pk["name"]), None)
        item = {"key": st["full_name"].split("/")[1], "repo": st["full_name"], "card": card,
                "lint": list(pk.get("lint") or []),
                "categories_warning": not any(t in cfg.categories for t in (st.get("topics") or []))}
        if pk.get("logo"):
            item["logo_url"] = raw_url(st["full_name"], st.get("default_branch"), pk["logo"]["path"])
        proposal_new.append(item)

    # ---- moves
    moves = []
    for key_l, e in cfg.entries.items():
        r = entry_repo.get(key_l)
        if r is None or r["full_name"].lower() == key_l:
            continue
        old_owner, old_name = e.repo.split("/", 1)
        new_owner, new_name = r["full_name"].split("/", 1)
        new_key = new_name if new_owner.lower() == OWNER.lower() else r["full_name"]
        st = repos_state.get(r["full_name"].lower())
        href = (st or {}).get("package", {}).get("href") if st else None
        old_url = f"{SITE}/{old_name}/" if old_owner.lower() == OWNER.lower() else None
        new_url = href or f"https://github.com/{r['full_name']}"
        redirect = None
        old_prev = (live or {}).get("repos", {}).get(key_l) or {}
        old_href = ((old_prev.get("package") or {}).get("href") or "")
        served = old_owner.lower() == OWNER.lower() and (
            old_prev.get("has_pages") or old_href.startswith(f"{SITE}/{old_name}/")
            or (not old_prev and r.get("has_pages")))
        if served and old_name not in cfg.redirects:
            target = new_url
            if target.startswith(SITE + "/"):
                target = target[len(SITE):]
            redirect = {old_name: target}
        moves.append({"old_key": e.key, "new_key": new_key, "old_repo": e.repo, "new_repo": r["full_name"],
                      "old_url": old_url, "new_url": new_url, "redirect": redirect})
    moves.sort(key=lambda m: m["old_key"].lower())

    # ---- comparison with the live listing
    live_names = {c.get("name") for c in live_listing}
    new_names = {c["name"] for c in cards}
    added = sorted(new_names - live_names, key=str.lower)
    removed = sorted(live_names - new_names - {None}, key=str.lower)

    cran_state = {c["name"]: cran[c["name"]] for c in cards if c["name"] in cran}
    for k in discovered:
        n = repos_state[k]["package"]["name"]
        if n in cran:
            cran_state[n] = cran[n]
    for rec in cran_state.values():
        rec.pop("other", None)

    state = {
        "version": STATE_VERSION,
        "hub_commit": commit,
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "run_url": run_url(),
        "repos": dict(sorted(repos_state.items())),
        "cran": dict(sorted(cran_state.items())),
        "listing": cards,
    }
    return {
        "state": state,
        "live_ok": live_ok,
        "added": added,
        "removed": removed,
        "proposal": {"new": proposal_new, "moves": moves},
        "problems": problems,
        "lint": lint,
        "notes": notes,
        "missing": missing,
        "_live": live,
    }


def write_outputs(root: Path, out: dict) -> None:
    live = out.pop("_live", None)
    (root / "_build").mkdir(exist_ok=True)
    (root / "_data").mkdir(exist_ok=True)
    with open(root / "_build" / "live.json", "w", encoding="utf-8") as f:
        json.dump(live, f, indent=1, ensure_ascii=False)
        f.write("\n")
    with open(root / "_build" / "collected.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
        f.write("\n")
    with open(root / "_data" / "packages.yml", "w", encoding="utf-8") as f:
        f.write("# Generated by scripts/collect.py: do not edit.\n")
        yaml.safe_dump(out["state"]["listing"], f, sort_keys=False, allow_unicode=True, width=1000)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent),
                    help="the hub's checkout (default: this script's repo)")
    ap.add_argument("--config", help="default: <root>/_quarto.yml")
    ap.add_argument("--refresh", action="store_true", help="ignore the live state's cache; read every repo")
    ap.add_argument("--fixture", help="replay recorded answers from this JSON file (no network)")
    ap.add_argument("--record", help="record every answer to this JSON file (for fixtures)")
    ap.add_argument("--no-maintainer-search", action="store_true",
                    help="don't search r-universe by maintainer email; use per-package and per-owner lookups")
    ap.add_argument("--hub-commit", help="use this instead of `git rev-parse HEAD`")
    args = ap.parse_args(argv)

    root = Path(args.root)
    try:
        cfg = load_config(args.config or root / "_quarto.yml")
    except ConfigError as e:
        print(f"hub: configuration error in _quarto.yml:\n{e}", file=sys.stderr)
        return 1

    if args.fixture:
        net: Net = FixtureNet(args.fixture)
    else:
        net = LiveNet()
    if args.record:
        net = RecordingNet(net)
    try:
        out = collect(net, cfg, root, refresh=args.refresh, search=not args.no_maintainer_search,
                      commit=args.hub_commit)
    except Fatal as e:
        print(f"hub: {e}", file=sys.stderr)
        return 2
    finally:
        if args.record:
            net.save(args.record)
    write_outputs(root, out)
    s = out["state"]
    print(f"collect: {len(s['listing'])} listed, {sum(1 for c in s['listing'] if 'cran' in c)} on CRAN, "
          f"{len(out['proposal']['new'])} proposed, {len(out['proposal']['moves'])} moves, "
          f"{len(out['problems'])} problems")
    for n in out["notes"]:
        print(f"  - {n}")
    if isinstance(net, FixtureNet) and net.misses:
        print(f"  (fixture: {len(net.misses)} requests had no recorded answer)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
