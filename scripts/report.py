#!/usr/bin/env python3
"""Report a hub run: issues, the proposals pull request, the run summary.

    python3 scripts/report.py --outcome outcome.json --repo owner/name
        [--config _quarto.yml] [--base main] [--dry-run]

Reads `outcome.json` (from check.py). See _dev/building.md ("Checks and
issues", "Proposed changes", "Editing `_quarto.yml`").

- **Issues match the state.** Each problem in the outcome has one open issue,
  found by the marker `<!-- hub-issue: <kind> <key> -->` at the end of its
  body, labelled `site` (site-failing) or `package` (not-a-package,
  duplicate-name); labels are created if missing. An open issue is updated
  when its text changed; a problem with no open issue gets a new one (so an
  issue closed by hand while its cause remains is opened again). Open issues
  with a marker whose problem is gone are closed with a comment.
- **Proposals.** New packages and moves become a sorted list of edits to
  `hub:` in `_quarto.yml`, hashed into `<!-- hub:proposal <sha256> -->`.
  Compared with the most recent pull request from `hub/proposals`: the same
  proposal (open, or closed without merging) → nothing; an empty proposal →
  the open pull request is closed; otherwise the branch is reset to the base
  branch plus one commit with the edits (force-push) and the open pull
  request updated, or a new one opened. The edits are made line by line,
  keeping comments, then checked by parsing the result; if it isn't what the
  edits should give, nothing is pushed and the run fails with the edits to
  make by hand in the summary.
- **Run summary** to $GITHUB_STEP_SUMMARY (stdout when unset): added and
  removed packages, failing sites, problems, the proposal, packages missing
  from the listing, notes, lint by package, and what was done on GitHub.

With --dry-run nothing is written to GitHub or pushed: the intended actions
are printed, and the proposal's edits are tried on --config. Issues and pull
requests are still read; if they can't be, the dry run goes on without them.

Exit status: 0 when the hub is fine (failing sites and other problems
included: they are issues). 1 for no readable outcome.json, `fatal` set, a
GitHub or git failure, or proposal edits that couldn't be made. 2 for bad
arguments.

Every GitHub call goes through gh(); every git call through Git.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hubconfig import ConfigError, parse_hub, repo_of  # noqa: E402

REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
ISSUE_MARKER_RE = re.compile(r"<!--\s*hub-issue:\s*(\S+)\s+(\S+)\s*-->")
PROPOSAL_MARKER_RE = re.compile(r"<!--\s*hub:proposal\s+([0-9a-f]{64})\s*-->")
BRANCH = "hub/proposals"
PR_TITLE = "hub: proposed changes"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
LABELS = {
    "site": ("d93f0b", "A listed package's documentation site isn't answering"),
    "package": ("fbca04", "A hub: packages: entry the hub can't list as it is"),
}
KIND_LABEL = {"site-failing": "site", "not-a-package": "package", "duplicate-name": "package"}
MAX_ERROR = 6000


# --------------------------------------------------------------------------
# GitHub and git


class GhError(Exception):
    """A failed `gh` command."""

    def __init__(self, args, returncode, stderr):
        self.args_ = list(args)
        self.returncode = returncode
        self.stderr = stderr or ""
        super().__init__(f"gh {' '.join(args[:4])} failed ({returncode}): {self.stderr.strip()}")

    @property
    def not_found(self):
        return "HTTP 404" in self.stderr or "Not Found" in self.stderr


def gh(args, input=None):
    """Run `gh` with `args` and return its stdout. The only call to GitHub."""
    proc = subprocess.run(["gh", *args], input=input, capture_output=True, text=True)
    if proc.returncode != 0:
        raise GhError(args, proc.returncode, proc.stderr)
    return proc.stdout


def api(method, path, data=None, paginate=False):
    args = ["api", "-X", method, path]
    if paginate:
        args += ["--paginate", "--slurp"]
    if data is not None:
        args += ["--input", "-"]
    out = gh(args, input=json.dumps(data) if data is not None else None)
    return json.loads(out) if out.strip() else None


class GitError(Exception):
    pass


class Git:
    """git in a working directory; the only call to git."""

    def __init__(self, cwd="."):
        self.cwd = str(cwd)

    def __call__(self, *args, cwd=None):
        proc = subprocess.run(["git", *args], cwd=cwd or self.cwd,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise GitError(f"git {' '.join(args[:3])} failed: {proc.stderr.strip()}")
        return proc.stdout


# --------------------------------------------------------------------------
# Markdown helpers: everything from outside data goes through these


_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#|~])")
SAFE_URL = re.compile(r"^https?://[^\s<>\"'()\[\]`\\]+$")


def md(text) -> str:
    """Inline Markdown that shows `text` as it is: no formatting, HTML,
    links or @-mentions."""
    return _esc(" ".join(str(text if text is not None else "").split()))


def _esc(s: str) -> str:
    s = html.escape(s, quote=False)
    s = _MD_SPECIAL.sub(r"\\\1", s)
    return s.replace("@", "@\u200b")


def code(text) -> str:
    """`text` as inline code it can't break out of."""
    s = " ".join(str(text).split())
    longest = max((len(m) for m in re.findall(r"`+", s)), default=0)
    tick = "`" * (longest + 1)
    pad = " " if s.startswith("`") or s.endswith("`") or not s else ""
    return f"{tick}{pad}{s}{pad}{tick}"


def md_spans(text) -> str:
    """Like md(), but `code spans` in `text` stay code (made safe by code())."""
    parts = re.split(r"(`[^`]+`)", " ".join(str(text if text is not None else "").split()))
    return "".join(code(p[1:-1]) if i % 2 else _esc(p) for i, p in enumerate(parts))


def link(text, url) -> str:
    if isinstance(url, str) and SAFE_URL.match(url):
        return f"[{md(text)}]({url})"
    return md(text)


def fence(text) -> str:
    longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
    f = "~" * max(3, longest + 1)
    return f"{f}\n{text}\n{f}"


def truncate(text, limit=MAX_ERROR) -> str:
    text = (text or "").strip() or "(no message)"
    return text if len(text) <= limit else text[:limit] + "\n… (truncated)"


def run_link(outcome):
    env = os.environ
    url = None
    if env.get("GITHUB_RUN_ID") and env.get("GITHUB_REPOSITORY"):
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        url = f"{server}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    url = url or (outcome or {}).get("run_url")
    number = env.get("GITHUB_RUN_NUMBER")
    return (f"run #{number}" if number else "run"), url


def run_ref(outcome) -> str:
    text, url = run_link(outcome)
    return link(text, url) if url else "a local run"


# --------------------------------------------------------------------------
# Proposal: edits and hash


OPS = ("rename", "add", "redirect")


def proposal_edits(proposal: dict | None) -> list[dict]:
    """The sorted list of edits to hub: for a proposal."""
    edits = []
    for new in (proposal or {}).get("new") or []:
        if new.get("key"):
            edits.append({"op": "add", "key": str(new["key"])})
    for mv in (proposal or {}).get("moves") or []:
        if mv.get("old_key") and mv.get("new_key") and mv["old_key"] != mv["new_key"]:
            edits.append({"op": "rename", "from": str(mv["old_key"]), "to": str(mv["new_key"])})
        for old, new in ((mv.get("redirect") or {}).items()):
            edits.append({"op": "redirect", "from": str(old), "to": str(new)})
    uniq = {json.dumps(e, sort_keys=True): e for e in edits}
    return sorted(uniq.values(), key=lambda e: (OPS.index(e["op"]), json.dumps(e, sort_keys=True)))


def proposal_hash(edits: list[dict]) -> str:
    canon = json.dumps(edits, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def decide(edits: list[dict], latest_pr: dict | None) -> str:
    """The one rule. `latest_pr`: the most recent pull request from the
    branch ({number, state, merged, hash}) or None.

    Returns "none", "close" or "push"."""
    is_open = bool(latest_pr) and latest_pr.get("state") == "open"
    if not edits:
        return "close" if is_open else "none"
    if latest_pr and latest_pr.get("hash") == proposal_hash(edits) and not latest_pr.get("merged"):
        return "none"
    return "push"


def describe_edit(e: dict) -> str:
    if e["op"] == "add":
        return f"add {code(e['key'] + ':')} to {code('hub: packages:')}"
    if e["op"] == "rename":
        return f"rename {code(e['from'] + ':')} to {code(e['to'] + ':')} in {code('hub: packages:')}"
    return f"add {code(e['from'] + ': ' + e['to'])} to {code('hub: redirects:')}"


# --------------------------------------------------------------------------
# Editing _quarto.yml line by line


class EditError(Exception):
    """The line edits can't be made, or don't give the expected config."""


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _split_value(rest: str) -> tuple[str, str]:
    """(value, comment) of what follows `key:` on a line."""
    m = re.search(r"(^|\s)#", rest)
    if m:
        return rest[:m.start()].strip(), rest[m.start():].strip()
    return rest.strip(), ""


def _block_end(lines, start, indent) -> tuple[int, int]:
    """For the key on line `start` at `indent`: (index of its last content
    line, or `start`; index of the first line after its block)."""
    last = start
    i = start + 1
    while i < len(lines):
        if _content(lines[i]):
            if _indent(lines[i]) <= indent:
                break
            last = i
        i += 1
    return last, i


def _find_key(lines, lo, hi, indent, key) -> int | None:
    pat = re.compile("^" + " " * indent + re.escape(key) + r":(?=\s|$)")
    for i in range(lo, hi):
        if pat.match(lines[i]):
            return i
    return None


def _child_indent(lines, lo, hi) -> int | None:
    for i in range(lo, hi):
        if _content(lines[i]):
            return _indent(lines[i])
    return None


def _scalar(s: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9/][A-Za-z0-9/._~:%+-]*", s) and not s.endswith(":"):
        return s
    return json.dumps(s)


def _hub(lines):
    h = next((i for i, l in enumerate(lines) if re.match(r"^hub:(?=\s|$)", l)), None)
    if h is None:
        raise EditError("no top-level `hub:` in _quarto.yml")
    value, _ = _split_value(lines[h][4:])
    if value:
        raise EditError("`hub:` is written inline")
    _, end = _block_end(lines, h, 0)
    ci = _child_indent(lines, h + 1, end)
    if ci is None:
        raise EditError("`hub:` is empty")
    return h, end, ci


def _mapping_block(lines, key, create=False):
    """(line of `key:` under hub:, its child indent, insert index, lines) —
    converting `key: {}` to a block. None if missing and not `create`."""
    h, end, ci = _hub(lines)
    k = _find_key(lines, h + 1, end, ci, key)
    if k is None:
        if not create:
            return None
        last, _ = _block_end(lines, h, 0)
        lines.insert(last + 1, " " * ci + f"{key}:")
        return last + 1, ci + 2, last + 2, lines
    value, comment = _split_value(lines[k][ci + len(key) + 1:])
    if value == "{}":
        head = " " * ci + f"{key}:"
        if comment:   # keep the comment where it was
            col = lines[k].index(comment, len(head))
            head += " " * max(2, col - len(head)) + comment
        lines[k] = head
        return k, ci + 2, k + 1, lines
    if value:
        raise EditError(f"`hub: {key}:` is written inline; edit it as a block")
    last, bend = _block_end(lines, k, ci)
    ei = _child_indent(lines, k + 1, bend)
    return k, (ei if ei is not None else ci + 2), last + 1, lines


def apply_edit(text: str, e: dict) -> str:
    lines = text.split("\n")
    if e["op"] == "add":
        found = _mapping_block(lines, "packages")
        if found is None:
            raise EditError("no `hub: packages:` to add to")
        _, ei, at, lines = found
        lines.insert(at, " " * ei + f"{_scalar(e['key'])}:")
    elif e["op"] == "rename":
        found = _mapping_block(lines, "packages")
        if found is None:
            raise EditError("no `hub: packages:`")
        k, ei, at, lines = found
        _, bend = _block_end(lines, k, _indent(lines[k]))
        i = _find_key(lines, k + 1, bend, ei, e["from"])
        if i is None:
            raise EditError(f"no line `{e['from']}:` in `hub: packages:`")
        lines[i] = " " * ei + _scalar(e["to"]) + lines[i][ei + len(e["from"]):]
    elif e["op"] == "redirect":
        _, ei, at, lines = _mapping_block(lines, "redirects", create=True)
        lines.insert(at, " " * ei + f"{_scalar(e['from'])}: {_scalar(e['to'])}")
    else:
        raise EditError(f"unknown edit {e['op']}")
    return "\n".join(lines)


def expected_doc(doc: dict, edits: list[dict]) -> dict:
    """The parsed _quarto.yml the edits should give."""
    doc = copy.deepcopy(doc)
    hub = doc.setdefault("hub", {})
    for e in edits:
        if e["op"] == "add":
            pk = hub.get("packages") or {}
            if e["key"] in pk:
                raise EditError(f"`{e['key']}` already has an entry")
            pk[e["key"]] = None
            hub["packages"] = pk
        elif e["op"] == "rename":
            pk = hub.get("packages") or {}
            if e["from"] not in pk:
                raise EditError(f"no entry `{e['from']}`")
            if e["to"] in pk:
                raise EditError(f"`{e['to']}` already has an entry")
            hub["packages"] = {(e["to"] if k == e["from"] else k): v for k, v in pk.items()}
        elif e["op"] == "redirect":
            rd = hub.get("redirects") or {}
            if e["from"] in rd:
                raise EditError(f"`{e['from']}` already has a redirect")
            rd[e["from"]] = e["to"]
            hub["redirects"] = rd
    return doc


def pending_edits(doc: dict, edits: list[dict]) -> list[dict]:
    """The edits not already made in `doc` (e.g. by hand on main since)."""
    hub = (doc or {}).get("hub") or {}
    repos = {repo_of(str(k)).lower() for k in (hub.get("packages") or {})}
    redirects = hub.get("redirects") or {}
    out = []
    for e in edits:
        if e["op"] == "add" and repo_of(e["key"]).lower() in repos:
            continue
        if e["op"] == "rename" and e["from"] not in (hub.get("packages") or {}) \
                and repo_of(e["to"]).lower() in repos:
            continue
        if e["op"] == "redirect" and redirects.get(e["from"]) == e["to"]:
            continue
        out.append(e)
    return out


def edit_config_text(text: str, edits: list[dict]) -> str:
    """`text` with the edits made line by line, verified by parsing."""
    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise EditError(f"_quarto.yml doesn't parse: {e}")
    want = expected_doc(doc, edits)
    new = text
    for e in edits:
        new = apply_edit(new, e)
    try:
        got = yaml.safe_load(new)
    except yaml.YAMLError as e:
        raise EditError(f"the edited _quarto.yml doesn't parse: {e}")
    if got != want:
        raise EditError("the edited _quarto.yml isn't what the edits should give "
                        "(a layout the line edits don't handle)")
    try:
        parse_hub(got.get("hub"), raw=got)
    except ConfigError as e:
        raise EditError(f"the edited hub: settings aren't valid: {e}")
    return new


def unified_diff(old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        "a/_quarto.yml", "b/_quarto.yml"))


# --------------------------------------------------------------------------
# Pull request body


def _versions(card: dict) -> str:
    parts = []
    if card.get("cran"):
        parts.append(f"CRAN {md(card['cran'])}")
    elif card.get("cran-archived"):
        parts.append("archived on CRAN")
    else:
        parts.append("not on CRAN")
    if card.get("version"):
        parts.append(f"development {md(card['version'])}")
    return ", ".join(parts)


def _docs(new: dict) -> str:
    card = new.get("card") or {}
    href = card.get("href")
    chk = new.get("docs_check") or {}
    if not href:
        return "none"
    if chk.get("ok") is True:
        state = "answered"
    elif chk.get("ok") is False:
        state = f"**didn't answer** ({md(chk.get('detail') or 'no detail')})"
    else:
        state = "not checked"
    return f"{link(href, href)}, {state}"


def _logo(new: dict) -> str:
    url = new.get("logo_url")
    if isinstance(url, str) and SAFE_URL.match(url):
        alt = html.escape(f"{(new.get('card') or {}).get('name', '')} logo", quote=True)
        return f'<img src="{html.escape(url, quote=True)}" alt="{alt}" height="80">'
    if (new.get("card") or {}).get("image"):
        return "yes"
    return "none: the card shows a plain hexagon"


def pr_body(outcome: dict, edits: list[dict]) -> str:
    prop = outcome.get("proposal") or {}
    news = prop.get("new") or []
    moves = prop.get("moves") or []
    out = [f"Proposed by the hub's {run_ref(outcome)}: edits to `hub:` in `_quarto.yml`.", ""]
    if news:
        out += [f"## New packages ({len(news)})", "",
                "Each gets an empty entry, with no `group:` yet: it is listed under "
                "**Other** until you give it one.", ""]
        for new in news:
            card = new.get("card") or {}
            name = card.get("name") or new.get("key")
            title = f" — {md(card['title'])}" if card.get("title") else ""
            repo = new.get("repo") or ""
            out += [f"### {md(name)}{title}", ""]
            out.append(f"- Entry: {code(str(new.get('key')) + ':')}")
            if repo:
                out.append(f"- Repository: {link(repo, 'https://github.com/' + repo)}")
            out.append(f"- Versions: {_versions(card)}")
            out.append(f"- Docs: {_docs(new)}")
            out.append(f"- Logo: {_logo(new)}")
            cats = card.get("categories") or []
            if cats and not new.get("categories_warning"):
                out.append(f"- Categories: {', '.join(md(c) for c in cats)}")
            else:
                out.append("- Categories: **none**: none of its GitHub topics is in "
                           "`hub: categories:`. Add a topic to the repo, or `categories:` to "
                           "its entry")
            lint = new.get("lint") or []
            if lint:
                out.append("- Lint:")
                out += [f"  - {md_spans(m)}" for m in lint]
            out.append("")
    if moves:
        out += [f"## Moves ({len(moves)})", ""]
        for mv in moves:
            old_repo, new_repo = mv.get("old_repo") or "", mv.get("new_repo") or ""
            line = (f"- {code(str(mv.get('old_key')))} → {code(str(mv.get('new_key')))}: "
                    f"{link(old_repo, 'https://github.com/' + old_repo)} → "
                    f"{link(new_repo, 'https://github.com/' + new_repo)}")
            out.append(line)
            if mv.get("old_url") or mv.get("new_url"):
                out.append(f"  - Docs: {link(mv.get('old_url') or '?', mv.get('old_url'))} → "
                           f"{link(mv.get('new_url') or '?', mv.get('new_url'))}")
            rd = mv.get("redirect") or {}
            if rd:
                for k, v in rd.items():
                    out.append(f"  - Redirect: {code(f'{k}: {v}')} in `hub: redirects:`")
            else:
                out.append("  - No redirect: the old path wasn't served under this domain")
        out.append("")
    out += ["## Edits", ""] + [f"- {describe_edit(e)}" for e in edits] + [""]
    out += ["---", "",
            "**Merge** to list the new packages and write the redirect stubs. **Close** to "
            "set this aside until the proposal changes. To decline a package for good, "
            "give its entry `listed: false` (here before merging, or on `main`).", "",
            "The branch is rebuilt from `main` whenever the proposal changes: edits you "
            "make on it are replaced if something new is proposed while this is open.", "",
            f"<!-- hub:proposal {proposal_hash(edits)} -->"]
    return "\n".join(out)


# --------------------------------------------------------------------------
# Reporter


def problem_body(problem: dict) -> str:
    return (problem.get("body") or "").rstrip() + \
        f"\n\n<!-- hub-issue: {problem['kind']} {problem['key']} -->"


class Reporter:
    def __init__(self, repo, outcome, *, config_path="_quarto.yml", base="main",
                 dry_run=False, api=api, git=None, log=print):
        self.repo = repo
        self.outcome = outcome
        self.config_path = Path(config_path)
        self.base = base
        self.dry_run = dry_run
        self.api = api
        self.git = git or Git(".")
        self.log = log
        self.actions = []     # (kind, text) for the summary
        self.errors = []      # GitHub or git failures
        self.proposal_status = None
        self.proposal_failed = None   # (reason, edits) when the edits can't be made
        self.diff = None
        self._labels = set()

    def note(self, kind, text):
        self.actions.append((kind, text))
        self.log(("would " if self.dry_run else "") + text)

    # -- issues

    def list_issues(self):
        """Open issues with a marker: {number, kind, key, title, body}."""
        pages = self.api("GET", f"repos/{self.repo}/issues?state=open&per_page=100",
                         paginate=True) or []
        items = []
        for page in pages:
            items.extend(page if isinstance(page, list) else [page])
        found = []
        for item in items:
            if "pull_request" in item or item.get("state", "open") != "open":
                continue
            marks = ISSUE_MARKER_RE.findall(item.get("body") or "")
            if marks:
                kind, key = marks[-1]
                found.append({"number": item["number"], "kind": kind, "key": key,
                              "title": item.get("title"), "body": item.get("body") or ""})
        return sorted(found, key=lambda i: i["number"])

    def ensure_label(self, name):
        if name in self._labels or self.dry_run:
            return
        try:
            self.api("GET", f"repos/{self.repo}/labels/{name}")
        except GhError as e:
            if not e.not_found:
                raise
            color, desc = LABELS[name]
            try:
                self.api("POST", f"repos/{self.repo}/labels",
                         {"name": name, "color": color, "description": desc})
                self.log(f"created label {name}")
            except GhError as e2:
                if "already_exists" not in e2.stderr and "HTTP 422" not in e2.stderr:
                    raise
        self._labels.add(name)

    def close_reason(self, kind, key):
        if kind == "site-failing":
            site = (self.outcome.get("sites") or {}).get(key)
            if site:
                return f"the site answers again ({site.get('url')})"
            return "the package is no longer listed"
        return "the problem is gone"

    def sync_issues(self):
        active = {}
        for p in self.outcome.get("problems") or []:
            if p.get("kind") and p.get("key"):
                active.setdefault((p["kind"], p["key"]), p)
        try:
            issues = self.list_issues()
        except GhError as e:
            if not self.dry_run:
                raise
            self.log(f"warning: can't read issues ({e}); assuming there are none")
            self.actions.append(("note", "issues couldn't be read: actions assume none exist"))
            issues = []

        seen = set()
        for key, p in active.items():
            mine = [i for i in issues if (i["kind"], i["key"]) == key]
            body = problem_body(p)
            title = p.get("title") or f"{key[0]}: {key[1]}"
            if mine:
                issue = mine[0]
                seen.add(issue["number"])
                if issue["body"].strip() != body.strip() or issue["title"] != title:
                    self.note("update", f"update #{issue['number']} ({key[0]} {key[1]})")
                    if not self.dry_run:
                        self.api("PATCH", f"repos/{self.repo}/issues/{issue['number']}",
                                 {"title": title, "body": body})
                for dup in mine[1:]:
                    self.close(dup, f"a duplicate of #{issue['number']}")
                    seen.add(dup["number"])
            else:
                self.note("create", f"open issue '{title}'")
                if self.dry_run:
                    continue
                labels = []
                label = KIND_LABEL.get(key[0])
                if label:
                    self.ensure_label(label)
                    labels.append(label)
                created = self.api("POST", f"repos/{self.repo}/issues",
                                   {"title": title, "body": body, "labels": labels})
                if created and created.get("number"):
                    self.actions[-1] = ("create", f"opened #{created['number']} '{title}'")

        for issue in issues:
            if issue["number"] in seen or (issue["kind"], issue["key"]) in active:
                continue
            self.close(issue, self.close_reason(issue["kind"], issue["key"]))

    def close(self, issue, reason):
        self.note("close", f"close #{issue['number']} ({issue['kind']} {issue['key']}): {reason}")
        if self.dry_run:
            return
        self.api("POST", f"repos/{self.repo}/issues/{issue['number']}/comments",
                 {"body": f"Closing: {md(reason)}. See {run_ref(self.outcome)}."})
        self.api("PATCH", f"repos/{self.repo}/issues/{issue['number']}",
                 {"state": "closed", "state_reason": "completed"})

    # -- proposals

    def latest_pr(self):
        owner = self.repo.split("/")[0]
        prs = self.api("GET", f"repos/{self.repo}/pulls?state=all&head={owner}:{BRANCH}"
                              f"&sort=created&direction=desc&per_page=1") or []
        if not prs:
            return None
        pr = prs[0]
        marks = PROPOSAL_MARKER_RE.findall(pr.get("body") or "")
        return {"number": pr["number"], "state": pr.get("state"),
                "merged": bool(pr.get("merged_at")), "hash": marks[-1] if marks else None}

    def build_branch(self, edits) -> bool:
        """Reset the proposals branch to the base branch plus one commit with
        the edits, and force-push. False if main already has them all."""
        git = self.git
        git("fetch", "--no-tags", "--depth=1", "origin", f"refs/heads/{self.base}")
        tmp = tempfile.mkdtemp(prefix="hub-proposals-")
        try:
            git("worktree", "add", "--detach", tmp, "FETCH_HEAD")
            path = Path(tmp) / "_quarto.yml"
            text = path.read_text(encoding="utf-8")
            todo = pending_edits(yaml.safe_load(text) or {}, edits)
            if not todo:
                return False
            new = edit_config_text(text, todo)
            self.diff = unified_diff(text, new)
            path.write_text(new, encoding="utf-8")
            git("add", "_quarto.yml", cwd=tmp)
            git("-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}",
                "commit", "-q", "-m", PR_TITLE, cwd=tmp)
            git("push", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tmp)
            return True
        finally:
            try:
                git("worktree", "remove", "--force", tmp)
            except GitError:
                shutil.rmtree(tmp, ignore_errors=True)

    def preview_edits(self, edits):
        """Dry run: try the edits on --config."""
        try:
            text = self.config_path.read_text(encoding="utf-8")
        except OSError as e:
            self.log(f"warning: can't read {self.config_path} to try the edits: {e}")
            return
        todo = pending_edits(yaml.safe_load(text) or {}, edits)
        if todo:
            self.diff = unified_diff(text, edit_config_text(text, todo))

    def sync_proposal(self):
        edits = proposal_edits(self.outcome.get("proposal"))
        try:
            pr = self.latest_pr()
        except GhError as e:
            if not self.dry_run:
                raise
            self.log(f"warning: can't read pull requests ({e}); assuming there are none")
            pr = None
        action = decide(edits, pr)
        ref = f"#{pr['number']}" if pr else None
        if action == "none":
            if edits:
                self.proposal_status = (f"unchanged since {ref} ({'open' if pr['state'] == 'open' else 'closed'}"
                                        "): nothing done")
            else:
                self.proposal_status = "nothing to propose"
            return
        if action == "close":
            self.proposal_status = f"nothing to propose: {'would close' if self.dry_run else 'closed'} {ref}"
            self.note("close", f"close pull request {ref} (nothing to propose)")
            if not self.dry_run:
                self.api("POST", f"repos/{self.repo}/issues/{pr['number']}/comments",
                         {"body": f"Closing: nothing left to propose. See {run_ref(self.outcome)}."})
                self.api("PATCH", f"repos/{self.repo}/pulls/{pr['number']}", {"state": "closed"})
            return

        # push
        try:
            if self.dry_run:
                self.preview_edits(edits)
                pushed = True
            else:
                pushed = self.build_branch(edits)
        except EditError as e:
            self.proposal_failed = (str(e), edits)
            self.proposal_status = "**the edits couldn't be made**: nothing was pushed"
            self.log(f"error: proposal edits failed: {e}")
            return
        if not pushed:
            self.proposal_status = f"`{self.base}` already has every proposed edit: nothing pushed"
            return
        self.note("push", f"reset {BRANCH} to {self.base} plus the edits (force-push)")
        body = pr_body(self.outcome, edits)
        if pr and pr["state"] == "open":
            self.note("update", f"update pull request {ref}")
            if not self.dry_run:
                self.api("PATCH", f"repos/{self.repo}/pulls/{pr['number']}",
                         {"title": PR_TITLE, "body": body})
            self.proposal_status = f"{'would update' if self.dry_run else 'updated'} {ref}"
        else:
            self.note("create", f"open pull request '{PR_TITLE}'")
            number = None
            if not self.dry_run:
                created = self.api("POST", f"repos/{self.repo}/pulls",
                                   {"title": PR_TITLE, "head": BRANCH, "base": self.base,
                                    "body": body})
                number = (created or {}).get("number")
            self.proposal_status = ("would open a pull request" if self.dry_run
                                    else f"opened #{number}" if number else "opened a pull request")

    def run(self):
        for step in (self.sync_issues, self.sync_proposal):
            try:
                step()
            except (GhError, GitError) as e:
                self.errors.append(str(e))
                self.log(f"error: {e}")


# --------------------------------------------------------------------------
# Summary


def _names(items) -> str:
    return ", ".join(md(x) for x in items) if items else "none"


def summary(outcome, reporter, dry_run) -> str:
    out = ["## Packages hub", ""]
    if outcome is None:
        out += ["**No readable `outcome.json`:** the build didn't finish. "
                "Nothing was reported on issues or proposed.", ""]
        return "\n".join(out)
    if outcome.get("fatal"):
        out += ["**The build stopped:**", "", fence(truncate(outcome["fatal"])), "",
                "Nothing was deployed, and issues and the proposals pull request were "
                "left as they were.", ""]
        return "\n".join(out)

    commit = (outcome.get("hub_commit") or "")[:7]
    out.append(f"{'Changed since the live site: rendered for deploy' if outcome.get('changed') else 'No change since the live site: nothing to deploy'}"
               f"{f' (hub {code(commit)})' if commit else ''}.")
    out.append("")

    out += ["### Added and removed", "",
            f"- Added: {_names(outcome.get('added'))}",
            f"- Removed: {_names(outcome.get('removed'))}", ""]

    sites = outcome.get("sites") or {}
    bad = {r: s for r, s in sites.items() if s.get("state") in ("failing", "failed-once")}
    out += ["### Sites", ""]
    if bad:
        for repo, s in sorted(bad.items(), key=lambda kv: (kv[1].get("state") != "failing", kv[0])):
            state = "**failing**" if s["state"] == "failing" else "failed once"
            out.append(f"- {md(s.get('name') or repo)}: {state}, {link(s.get('url'), s.get('url'))} "
                       f"({md(s.get('detail') or 'no detail')})")
    else:
        out.append(f"- All {len(sites)} sites answer.")
    out.append("")

    problems = outcome.get("problems") or []
    if problems:
        out += ["### Problems", ""]
        out += [f"- {md(p.get('title') or p.get('key'))} ({code(p.get('kind'))})" for p in problems]
        out.append("")

    edits = proposal_edits(outcome.get("proposal"))
    out += ["### Proposed changes", ""]
    if edits:
        out += [f"- {describe_edit(e)}" for e in edits]
    if reporter is not None and reporter.proposal_status:
        out.append(f"- Pull request: {reporter.proposal_status}")
    elif not edits:
        out.append("- Nothing to propose.")
    if reporter is not None and reporter.proposal_failed:
        reason, failed = reporter.proposal_failed
        out += ["", f"The line edits to `_quarto.yml` failed: {md(reason)}. Make these by hand "
                "on `main`:", ""] + [f"1. {describe_edit(e)}" for e in failed]
    if reporter is not None and reporter.diff and dry_run:
        out += ["", "<details><summary>The edits, tried on the local _quarto.yml</summary>", "",
                fence(reporter.diff), "", "</details>"]
    out.append("")

    missing = outcome.get("missing") or []
    if missing:
        out += ["### On r-universe, not listed", "",
                "Packages you maintain with no entry under `hub: packages:` "
                "(`listed: false` silences one):", ""]
        out += [f"- {md(m.get('package'))} ({md(m.get('universe'))})" for m in missing]
        out.append("")

    notes = outcome.get("notes") or []
    if notes:
        out += ["### Notes", ""] + [f"- {n}" for n in notes] + [""]

    lint = outcome.get("lint") or {}
    if any(lint.values()):
        out += ["### Lint", ""]
        for name in sorted(lint, key=str.lower):
            if lint[name]:
                out.append(f"- **{md(name)}**")
                out += [f"  - {md_spans(m)}" for m in lint[name]]
        out.append("")

    if reporter is not None:
        out += ["### GitHub" + (" (dry run: nothing changed)" if dry_run else ""), ""]
        if reporter.actions:
            out += [f"- {('would ' if dry_run and k != 'note' else '')}{md(t)}"
                    for k, t in reporter.actions]
        else:
            out.append("- nothing to do")
        out += [f"- **error:** {md(e)}" for e in reporter.errors]
        out.append("")
    return "\n".join(out)


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")
    else:
        print(text)


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--outcome", required=True, type=Path)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--config", default="_quarto.yml", type=Path,
                    help="the _quarto.yml to try the edits on in a dry run")
    ap.add_argument("--base", default="main")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if not REPO_RE.match(args.repo):
        print(f"error: invalid --repo {args.repo!r} (expected owner/name)", file=sys.stderr)
        return 2

    outcome = load_json(args.outcome)
    if not isinstance(outcome, dict):
        print(f"error: no readable outcome at {args.outcome}", file=sys.stderr)
        write_summary(summary(None, None, args.dry_run))
        return 1

    reporter = None
    if not outcome.get("fatal"):
        log = (lambda m: print(m, file=sys.stderr)) if not os.environ.get("GITHUB_STEP_SUMMARY") else print
        reporter = Reporter(args.repo, outcome, config_path=args.config, base=args.base,
                            dry_run=args.dry_run, log=log)
        reporter.run()

    write_summary(summary(outcome, reporter, args.dry_run))

    status = 0
    if outcome.get("fatal"):
        print("error: the build was fatal", file=sys.stderr)
        status = 1
    if reporter is not None and (reporter.errors or reporter.proposal_failed):
        status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
