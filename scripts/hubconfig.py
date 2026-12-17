"""Read and validate `hub:` in `_quarto.yml`, shared by every hub script.

    from hubconfig import load_config, ConfigError
    cfg = load_config("_quarto.yml")

A mistake here is a mistake in this repo, so it raises ConfigError, and the
build fails (see _dev/configuration.md, "Failing the build").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

OWNER = "mitchelloharawild"
LIFECYCLES = ("experimental", "stable", "superseded", "deprecated")
HUB_KEYS = {"maintainer", "categories", "groups", "packages", "redirects"}
ENTRY_KEYS = {"listed", "categories", "lifecycle", "group"}
GROUP_KEYS = {"name", "blurb", "color"}
OTHER_GROUP = "other"   # section for listed packages with no `group`
REPO_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class ConfigError(Exception):
    """A mistake in `hub:`; the build fails."""


@dataclass
class Group:
    id: str
    name: str
    blurb: str = ""
    color: str = "#475569"


@dataclass
class Entry:
    key: str                       # as written in _quarto.yml
    repo: str                      # owner/repo
    listed: bool = True
    categories: list[str] | None = None   # None: from GitHub topics
    lifecycle: str | None = None
    group: str | None = None       # None: the "Other" section

    @property
    def own(self) -> bool:
        return self.repo.split("/")[0].lower() == OWNER.lower()


@dataclass
class Config:
    maintainer: str
    categories: dict[str, str]     # topic -> label, in order
    groups: list[Group]            # in order
    entries: dict[str, Entry]      # lowercased owner/repo -> entry, in file order
    redirects: dict[str, str]      # old path -> new URL
    raw: dict = field(repr=False, default_factory=dict)

    def entry(self, full_name: str) -> Entry | None:
        return self.entries.get(full_name.lower())

    def group(self, gid: str | None) -> Group:
        for g in self.groups:
            if g.id == gid:
                return g
        return Group(OTHER_GROUP, "Other", "", "#475569")


def repo_of(key: str) -> str:
    """`ggtime` -> `mitchelloharawild/ggtime`; `owner/repo` unchanged."""
    return key if "/" in key else f"{OWNER}/{key}"


def load_config(path: str | Path = "_quarto.yml") -> Config:
    text = Path(path).read_text(encoding="utf-8")
    doc = yaml.safe_load(text) or {}
    return parse_hub(doc.get("hub"), raw=doc)


def parse_hub(hub, raw=None) -> Config:
    errs: list[str] = []
    if not isinstance(hub, dict):
        raise ConfigError("`hub:` is missing from _quarto.yml or is not a mapping")
    for k in hub:
        if k not in HUB_KEYS:
            errs.append(f"hub: unknown key `{k}` (expected one of {sorted(HUB_KEYS)})")

    maintainer = hub.get("maintainer")
    if not isinstance(maintainer, str) or "@" not in maintainer:
        errs.append("hub: maintainer: must be an email address")
        maintainer = ""

    categories = hub.get("categories") or {}
    if not isinstance(categories, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in categories.items()
    ):
        errs.append("hub: categories: must map GitHub topics to labels")
        categories = {}

    groups: list[Group] = []
    graw = hub.get("groups") or {}
    if not isinstance(graw, dict):
        errs.append("hub: groups: must be a mapping of id to {name, blurb, color}")
        graw = {}
    for gid, g in graw.items():
        where = f"hub: groups: {gid}"
        if gid == OTHER_GROUP:
            errs.append(f"{where}: `{OTHER_GROUP}` is reserved for packages with no group")
        if not isinstance(g, dict):
            errs.append(f"{where}: must be a mapping with `name`")
            continue
        for k in g:
            if k not in GROUP_KEYS:
                errs.append(f"{where}: unknown setting `{k}`")
        if not isinstance(g.get("name"), str) or not g["name"].strip():
            errs.append(f"{where}: `name` is required")
        color = g.get("color", "#475569")
        if not isinstance(color, str) or not COLOR_RE.match(color):
            errs.append(f"{where}: `color` must be a hex colour such as \"#0F766E\"")
        groups.append(Group(str(gid), str(g.get("name", gid)), str(g.get("blurb") or ""), str(color)))
    group_ids = {g.id for g in groups}

    entries: dict[str, Entry] = {}
    praw = hub.get("packages") or {}
    if not isinstance(praw, dict):
        errs.append("hub: packages: must be a mapping keyed by repo")
        praw = {}
    for key, val in praw.items():
        key = str(key)
        where = f"hub: packages: {key}"
        repo = repo_of(key)
        if not REPO_RE.match(repo):
            errs.append(f"{where}: not a repo name (`repo` or `owner/repo`)")
            continue
        if repo.lower() in entries:
            errs.append(f"{where}: the same repo as `{entries[repo.lower()].key}`")
            continue
        e = Entry(key=key, repo=repo)
        if val is None:
            pass
        elif not isinstance(val, dict):
            errs.append(f"{where}: must be empty or a mapping of settings")
        else:
            for k, v in val.items():
                if k not in ENTRY_KEYS:
                    errs.append(f"{where}: unknown setting `{k}`")
                elif k == "listed":
                    if not isinstance(v, bool):
                        errs.append(f"{where}: `listed` must be true or false")
                    else:
                        e.listed = v
                elif k == "categories":
                    if not isinstance(v, list) or not all(isinstance(c, str) for c in v):
                        errs.append(f"{where}: `categories` must be a list of topics")
                    else:
                        bad = [c for c in v if c not in categories]
                        if bad:
                            errs.append(f"{where}: categories {bad} aren't keys of hub: categories:")
                        e.categories = list(v)
                elif k == "lifecycle":
                    if v not in LIFECYCLES:
                        errs.append(f"{where}: `lifecycle` must be one of {list(LIFECYCLES)}")
                    else:
                        e.lifecycle = v
                elif k == "group":
                    if v not in group_ids:
                        errs.append(f"{where}: group `{v}` isn't a key of hub: groups:")
                    else:
                        e.group = v
        entries[repo.lower()] = e

    redirects = hub.get("redirects") or {}
    if not isinstance(redirects, dict):
        errs.append("hub: redirects: must map old paths to new URLs")
        redirects = {}
    clean_redirects: dict[str, str] = {}
    for old, new in redirects.items():
        old = str(old).strip("/")
        if not old or not NAME_RE.match(old):
            errs.append(f"hub: redirects: `{old}` must be a single path segment")
        elif not isinstance(new, str) or not (new.startswith("/") or new.startswith("https://")):
            errs.append(f"hub: redirects: {old}: target must be root-relative or https://")
        else:
            clean_redirects[old] = new

    if errs:
        raise ConfigError("\n".join(errs))
    return Config(maintainer, dict(categories), groups, entries, clean_redirects, raw or {})
