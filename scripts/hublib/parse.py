"""Parsing package files without R: DESCRIPTION (DCF), Description links,
README lifecycle badges, and URL helpers. See _dev/metadata.md."""

from __future__ import annotations

import html
import re

# ---------------------------------------------------------------- DCF

_FIELD_RE = re.compile(r"^([^\s:]+):[ \t]*(.*)$")


def parse_dcf(text: str) -> dict[str, str]:
    """Parse the first record of a DCF file.

    Continuation lines (starting with whitespace) are joined to the previous
    field with a newline, each line stripped; use `collapse()` or
    `paragraphs()` on the value. Field names are case-sensitive. Parsing
    stops at the first blank line after a field (the end of the record).
    """
    fields: dict[str, list[str]] = {}
    cur = None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            if fields:
                break
            continue
        if line[0] in " \t":
            if cur is not None:
                fields[cur].append(line.strip())
            continue
        m = _FIELD_RE.match(line)
        if m:
            cur = m.group(1)
            fields[cur] = [m.group(2).strip()]
        else:
            cur = None          # a malformed line: ignored, as is what follows it
    return {k: "\n".join(v).strip("\n") for k, v in fields.items()}


def collapse(value: str | None) -> str:
    """Whitespace collapsed to single spaces."""
    return " ".join((value or "").split())


def paragraphs(value: str | None) -> list[str]:
    """A DCF value split at continuation lines of only `.`, each paragraph
    with its whitespace collapsed. Empty paragraphs are dropped."""
    out, cur = [], []
    for line in (value or "").split("\n"):
        if line.strip() == ".":
            out.append(collapse(" ".join(cur)))
            cur = []
        else:
            cur.append(line)
    out.append(collapse(" ".join(cur)))
    return [p for p in out if p]


def split_urls(value: str | None) -> list[str]:
    """The URL field: entries separated by commas and/or whitespace."""
    return [u for u in re.split(r"[,\s]+", value or "") if u]


# ---------------------------------------------------------------- linkify

_DOI_RE = re.compile(r"&lt;doi:([^&]+)&gt;", re.IGNORECASE)
_ARXIV_RE = re.compile(r"&lt;arXiv:([^&]+)&gt;", re.IGNORECASE)
_URL_RE = re.compile(r"&lt;((?:http|ftp)[^&]+)&gt;")


def linkify(text: str) -> str:
    """Description text → HTML, as pkgdown 2.2.1's `linkify()`: escape, then
    `<doi:X>`, `<arXiv:X>` and `<http…>`/`<ftp…>` become links, the angle
    brackets kept."""
    s = html.escape(text, quote=True).replace("&#x27;", "&#39;")
    s = _DOI_RE.sub(lambda m: f"&lt;<a href='https://doi.org/{m.group(1)}'>doi:{m.group(1)}</a>&gt;", s)
    s = _ARXIV_RE.sub(lambda m: f"&lt;<a href='https://arxiv.org/abs/{m.group(1)}'>arXiv:{m.group(1)}</a>&gt;", s)
    s = _URL_RE.sub(lambda m: f"&lt;<a href='{m.group(1)}'>{m.group(1)}</a>&gt;", s)
    return s


# ---------------------------------------------------------------- lifecycle

STAGES = ("experimental", "stable", "superseded", "deprecated")
OLD_STAGES = {
    "maturing": "experimental",
    "questioning": "stable",
    "dormant": "stable",
    "retired": "deprecated",
    "soft-deprecated": "deprecated",
    "defunct": "deprecated",
    "archived": "deprecated",
}

# URLs in markdown (`](url)`, `[x]: url`) and HTML (`src=`, `href=`), in order
_README_URL_RE = re.compile(
    r"""\]\(\s*<?([^)\s>]+)|^\s*\[[^\]]+\]:\s*<?(\S+?)>?\s*$|(?:src|href)\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE | re.MULTILINE,
)
# What names a stage in a lifecycle badge's image or link URL
_STAGE_URL_RES = (
    # shields.io writes a literal "-" as "--": lifecycle-soft--deprecated-orange
    re.compile(r"img\.shields\.io/badge/lifecycle-((?:[A-Za-z]|--)+)-[0-9A-Za-z]+", re.I),
    re.compile(r"lifecycle\.r-lib\.org/articles/stages\.html#([A-Za-z-]+)", re.I),
    re.compile(r"tidyverse\.org/lifecycle/?#([A-Za-z-]+)", re.I),
    re.compile(r"(?:^|/)lifecycle-([A-Za-z-]+)\.svg", re.I),
)


def readme_lifecycle(readme: str | None) -> str | None:
    """The stage named by the first lifecycle badge in a README, as written
    (lowercase), or None. Not mapped: see `map_stage()`."""
    if not readme:
        return None
    for m in _README_URL_RE.finditer(readme):
        url = next(g for g in m.groups() if g)
        for rx in _STAGE_URL_RES:
            s = rx.search(url)
            if s:
                return s.group(1).replace("--", "-").lower()
    return None


def map_stage(stage: str | None) -> str | None:
    """A README stage → one of STAGES, or None if unknown."""
    if not stage:
        return None
    stage = stage.lower()
    if stage in STAGES:
        return stage
    return OLD_STAGES.get(stage)


# ---------------------------------------------------------------- URLs

def is_github_url(url: str) -> bool:
    return bool(re.match(r"^https?://(www\.)?github\.com(/|$)", url, re.I))


def names_repo(text: str | None, full_name: str) -> bool:
    """Whether a URL/BugReports value names github.com/<owner>/<repo>."""
    if not text:
        return False
    rx = re.compile(
        r"github\.com/" + re.escape(full_name) + r"(?:\.git)?(?=$|[/#?\s,>)])", re.IGNORECASE
    )
    return bool(rx.search(text))
