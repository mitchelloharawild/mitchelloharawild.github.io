#!/usr/bin/env python3
"""Rebuild tests/fixtures/github.json from a recorded real run.

    python3 scripts/collect.py --refresh --no-maintainer-search --record /tmp/rec.json
    python3 tests/fixtures/make_github_fixture.py /tmp/rec.json

Keeps a few representative repos, scrubs every email address to
maintainer@example.org, shrinks logos to placeholders, and adds the parts
that can't be recorded during development:

- the r-universe maintainer searches (built from the per-package answers;
  the answer shape is ASSUMED and must be confirmed on the first CI run);
- a repo with a DESCRIPTION but no NAMESPACE (none of the real non-fork
  repos has one today), made from a workshop repo;
- `grafts`' CRAN lookups and logo (it was not a card in the recorded run).
"""

import json
import re
import sys
from pathlib import Path

OWN = ["ggtime", "vitae", "hextile", "grafts", "workshop-fable-2025", "calcal"]
EXT = ["tidyverts/tsibble"]
EMAIL = "maintainer@example.org"
PLACEHOLDER_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><title>{}</title></svg>'
REST_KEYS = ["name", "full_name", "owner", "fork", "archived", "private", "default_branch", "has_pages",
             "homepage", "topics", "pushed_at", "description", "html_url"]
UNIV_KEYS = ["Package", "Title", "Version", "Maintainer", "URL", "BugReports", "Date/Publication",
             "_user", "RemoteUrl"]
SEARCH = "api/search?q=maintainer:maintainer@example.org&limit=1000"


def scrub(obj):
    s = json.dumps(obj, ensure_ascii=False)
    s = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", EMAIL, s)
    return json.loads(s)


def main(src):
    rec = json.loads(Path(src).read_text())
    keep = {f"mitchelloharawild/{n}".lower() for n in OWN} | {e.lower() for e in EXT}
    fx = {"_comment": [
        "Recorded from real answers on 2026-12-17, trimmed by make_github_fixture.py.",
        "Emails replaced by maintainer@example.org; logos replaced by placeholders.",
        "SYNTHETIC: the two r-universe maintainer searches (answer shape ASSUMED: "
        "{results: [...]}, to confirm on the first CI run), the DESCRIPTION of "
        "workshop-fable-2025 (no NAMESPACE), and grafts' CRAN lookups and logo.",
    ], "rest": {}, "graphql": {}, "http": {}}

    own_path = "/users/mitchelloharawild/repos?per_page=100&type=owner"
    own = [r for r in rec["rest"][own_path]["data"] if r["full_name"].lower() in keep]
    fx["rest"][own_path] = {"status": 200, "data": [
        {k: ({"login": r["owner"]["login"]} if k == "owner" else r.get(k)) for k in REST_KEYS} for r in own]}
    for e in EXT:
        r = rec["rest"][f"/repos/{e}"]
        fx["rest"][f"/repos/{e}"] = {"status": r["status"], "data": {
            k: ({"login": r["data"]["owner"]["login"]} if k == "owner" else r["data"].get(k)) for k in REST_KEYS}}

    for k in keep:
        node = rec["graphql"].get(k)
        if node and node.get("readme") and node["readme"].get("text"):
            node["readme"]["text"] = node["readme"]["text"][:3000]
        fx["graphql"][k] = node
    ws = fx["graphql"]["mitchelloharawild/workshop-fable-2025"]
    ws["desc"] = {"text": "Package: workshopfable\nTitle: Workshop Dependencies\nVersion: 0.0.1\n"
                          "Imports:\n    fable,\n    tsibble\n"}

    names = {"ggtime", "vitae", "hextile", "grafts", "tsibble"}
    for key, a in rec["http"].items():
        url = key.split(" ", 1)[1]
        if url.endswith("/hub.json") or re.search(r"r-universe\.dev/api/packages$", url) \
                or any(re.search(rf"[/=]{re.escape(n)}(?:[/.]|$)", url) for n in names) \
                or any(f"/{n}." in url for n in names):
            fx["http"][key] = dict(a)
    for key in list(fx["http"]):
        if "raw.githubusercontent.com" in key:
            fx["http"][key] = {"status": 200, "headers": {}, "text": PLACEHOLDER_SVG.format(key.rsplit("/", 1)[1])}
        elif re.search(r"cran\.r-universe\.dev/api/packages/", key) and fx["http"][key]["status"] == 200:
            d = json.loads(fx["http"][key]["text"])
            fx["http"][key]["text"] = json.dumps({k: d.get(k) for k in UNIV_KEYS})
        elif re.search(r"\.r-universe\.dev/api/packages$", key):
            d = json.loads(fx["http"][key]["text"])
            d = [{k: p.get(k) for k in UNIV_KEYS} for p in d if p.get("Package") in names]
            fx["http"][key]["text"] = json.dumps(d)
        elif "cran.r-project.org" in key:
            fx["http"][key]["text"] = fx["http"][key].get("text", "")[:2000]
    fx["http"]["GET https://cran.r-universe.dev/api/packages/grafts"] = {"status": 404, "headers": {}, "text": "{}"}
    fx["http"]["GET https://cran.r-project.org/web/packages/grafts/"] = {"status": 404, "headers": {}, "text": ""}
    fx["http"]["GET https://raw.githubusercontent.com/mitchelloharawild/grafts/main/man/figures/logo.svg"] = {
        "status": 200, "headers": {}, "text": PLACEHOLDER_SVG.format("logo.svg")}

    # SYNTHETIC maintainer searches, from the per-package answers.
    cran = []
    for key, a in fx["http"].items():
        if re.search(r"cran\.r-universe\.dev/api/packages/", key) and a["status"] == 200:
            cran.append(json.loads(a["text"]))
    fx["http"][f"GET https://cran.r-universe.dev/{SEARCH}"] = {"status": 200, "headers": {}, "text": json.dumps(
        {"results": sorted(cran, key=lambda p: p["Package"]), "query": {}, "skip": 0, "limit": 1000,
         "total": len(cran)})}
    allu = []
    for key, a in fx["http"].items():
        if re.search(r"//\w+\.r-universe\.dev/api/packages$", key) and a["status"] == 200:
            allu += json.loads(a["text"])
    allu += [dict(p) for p in cran]
    allu.append({"Package": "elsewherepkg", "Title": "A Package Not Listed", "Version": "1.0.0",
                 "Maintainer": f"Maintainer Name <{EMAIL}>", "_user": "someorg",
                 "RemoteUrl": "https://github.com/someorg/elsewherepkg"})
    fx["http"][f"GET https://r-universe.dev/{SEARCH}"] = {"status": 200, "headers": {}, "text": json.dumps(
        {"results": allu, "query": {}, "skip": 0, "limit": 1000, "total": len(allu)})}

    fx = scrub(fx)
    out = Path(__file__).with_name("github.json")
    out.write_text(json.dumps(fx, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"wrote {out}: {len(fx['graphql'])} repos, {len(fx['http'])} HTTP answers")


if __name__ == "__main__":
    main(sys.argv[1])
