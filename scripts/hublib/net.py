"""The only place the hub's collect step touches the network.

Every REST, GraphQL and HTTP request goes through a `Net`:

- `LiveNet`: `gh api` for GitHub (REST and GraphQL, with the caller's
  `gh` auth or `GITHUB_TOKEN`), `urllib` for everything else;
- `FixtureNet`: replays answers recorded in a JSON file, with no network;
- `RecordingNet`: wraps a `LiveNet` and keeps every answer, to write a
  fixture.

Fixture format (`tests/fixtures/github.json`)::

    {
      "rest":    {"<path>": {"status": 200, "data": <json>}},
      "graphql": {"<lowercase owner/repo>": <repository node> | null},
      "http":    {"GET <url>" | "HEAD <url>":
                    {"status": 200, "headers": {"location": "..."},
                     "text": "..." | "base64": "..."}}
    }

GraphQL answers are stored per repo and reassembled for whatever aliased
query is asked, so batching can change without re-recording.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

USER_AGENT = "pkg-hub-collect (+https://pkg.mitchelloharawild.com/)"
TIMEOUT = 30


@dataclass
class Resp:
    status: int                     # 0: no answer (network error, timeout)
    headers: dict = field(default_factory=dict)   # lowercase names
    body: bytes = b""
    url: str = ""                   # final URL after redirects

    @property
    def ok(self) -> bool:
        return self.status == 200

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.body.decode("utf-8"))


class Net:
    """Interface. Subclasses implement the four primitives."""

    def rest(self, path: str) -> tuple[int, object]:
        """GET one REST path. Returns (status, json or None); status 0 if
        there was no answer."""
        raise NotImplementedError

    def rest_pages(self, path: str) -> list:
        """GET every page of a REST list. Raises RuntimeError on failure."""
        raise NotImplementedError

    def graphql(self, query: str) -> dict:
        """POST a GraphQL query. Returns the response body ({data, errors});
        raises RuntimeError when there is no usable answer."""
        raise NotImplementedError

    def request(self, method: str, url: str) -> Resp:
        """One HTTP request, redirects not followed."""
        raise NotImplementedError

    # -- helpers built on the primitives ---------------------------------

    def get(self, url: str, follow: bool = True) -> Resp:
        return self._follow("GET", url) if follow else self.request("GET", url)

    def head(self, url: str, follow: bool = True) -> Resp:
        return self._follow("HEAD", url) if follow else self.request("HEAD", url)

    def answers_200(self, url: str) -> tuple[bool, str]:
        """HEAD (following redirects), GET if HEAD isn't allowed. Returns
        (ok, detail)."""
        r = self.head(url)
        if r.status in (405, 501):
            r = self.get(url)
        if r.status == 0:
            return False, "no answer"
        return r.status == 200, f"HTTP {r.status}"

    def _follow(self, method: str, url: str, hops: int = 10) -> Resp:
        for _ in range(hops):
            r = self.request(method, url)
            if r.status in (301, 302, 303, 307, 308) and r.headers.get("location"):
                url = urllib.parse.urljoin(url, r.headers["location"])
                continue
            r.url = r.url or url
            return r
        return Resp(0, {}, b"", url)



class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LiveNet(Net):
    def __init__(self, retries: int = 2):
        self.retries = retries
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _gh(self, args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["gh", "api", *args], input=stdin, capture_output=True, text=True, timeout=300
        )

    def rest(self, path):
        for attempt in range(self.retries + 1):
            p = self._gh(["-i", "-H", "Accept: application/vnd.github+json", path])
            head, _, body = p.stdout.partition("\r\n\r\n")
            if not body and "\n\n" in p.stdout:
                head, _, body = p.stdout.partition("\n\n")
            m = re.match(r"HTTP/[\d.]+ (\d+)", head)
            if m:
                status = int(m.group(1))
                if status >= 500 and attempt < self.retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                try:
                    data = json.loads(body) if body.strip() else None
                except json.JSONDecodeError:
                    data = None
                return status, data
            if attempt < self.retries:
                time.sleep(2 * (attempt + 1))
        return 0, None

    def rest_pages(self, path):
        p = self._gh(["--paginate", "--slurp", path])
        if p.returncode != 0:
            raise RuntimeError(f"gh api {path}: {p.stderr.strip()}")
        pages = json.loads(p.stdout)
        out = []
        for page in pages:
            out.extend(page)
        return out

    def graphql(self, query):
        last = ""
        for attempt in range(self.retries + 1):
            p = self._gh(["graphql", "--input", "-"], stdin=json.dumps({"query": query}))
            # gh exits non-zero when the answer has `errors`, but still prints it
            try:
                body = json.loads(p.stdout)
                if isinstance(body, dict) and ("data" in body or "errors" in body):
                    return body
            except json.JSONDecodeError:
                pass
            last = p.stderr.strip()
            if attempt < self.retries:
                time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"GraphQL: no answer ({last})")

    def request(self, method, url):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
        for attempt in range(self.retries + 1):
            try:
                with self._opener.open(req, timeout=TIMEOUT) as f:
                    body = f.read() if method != "HEAD" else b""
                    return Resp(f.status, {k.lower(): v for k, v in f.headers.items()}, body, url)
            except urllib.error.HTTPError as e:
                body = b""
                try:
                    body = e.read() if method != "HEAD" else b""
                except Exception:
                    pass
                if e.code >= 500 and attempt < self.retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                return Resp(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body, url)
            except Exception:
                if attempt < self.retries:
                    time.sleep(2 * (attempt + 1))
                    continue
        return Resp(0, {}, b"", url)


ALIAS_RE = re.compile(r'(\w+):\s*repository\(owner:\s*"([^"]+)",\s*name:\s*"([^"]+)"\)')


class FixtureNet(Net):
    """Replays a recorded fixture. Requests it has no answer for get status 0
    (no answer) and are listed in `misses`."""

    def __init__(self, fixture: dict | str):
        if isinstance(fixture, str):
            with open(fixture, encoding="utf-8") as f:
                fixture = json.load(f)
        self.fx = fixture
        self.misses: list[str] = []
        self.calls: list[str] = []

    def rest(self, path):
        self.calls.append(f"REST {path}")
        a = self.fx.get("rest", {}).get(path)
        if a is None:
            self.misses.append(f"REST {path}")
            return 0, None
        return a["status"], a.get("data")

    def rest_pages(self, path):
        status, data = self.rest(path)
        if status != 200:
            raise RuntimeError(f"fixture: no answer for {path}")
        return data

    def graphql(self, query):
        self.calls.append("GRAPHQL")
        gq = self.fx.get("graphql", {})
        data, errors = {}, []
        for alias, owner, name in ALIAS_RE.findall(query):
            key = f"{owner}/{name}".lower()
            if key not in gq:
                self.misses.append(f"GRAPHQL {key}")
                data[alias] = None
                errors.append({"path": [alias], "message": "not in fixture"})
            else:
                data[alias] = gq[key]
                if gq[key] is None:
                    errors.append({"path": [alias], "type": "NOT_FOUND",
                                   "message": f"Could not resolve to a Repository with the name '{key}'."})
        data["rateLimit"] = {"cost": 1, "remaining": 4999}
        out = {"data": data}
        if errors:
            out["errors"] = errors
        return out

    def request(self, method, url):
        self.calls.append(f"{method} {url}")
        a = self.fx.get("http", {}).get(f"{method} {url}")
        if a is None and method == "HEAD":
            g = self.fx.get("http", {}).get(f"GET {url}")
            if g is not None:
                a = {**g, "text": ""}
                a.pop("base64", None)
        if a is None:
            self.misses.append(f"{method} {url}")
            return Resp(0, {}, b"", url)
        if "base64" in a:
            body = base64.b64decode(a["base64"])
        else:
            body = (a.get("text") or "").encode("utf-8")
        return Resp(a["status"], dict(a.get("headers") or {}), body, url)


class RecordingNet(Net):
    """Calls a real Net and records its answers in the fixture format."""

    def __init__(self, inner: Net):
        self.inner = inner
        self.fx = {"rest": {}, "graphql": {}, "http": {}}

    def rest(self, path):
        status, data = self.inner.rest(path)
        self.fx["rest"][path] = {"status": status, "data": data}
        return status, data

    def rest_pages(self, path):
        data = self.inner.rest_pages(path)
        self.fx["rest"][path] = {"status": 200, "data": data}
        return data

    def graphql(self, query):
        body = self.inner.graphql(query)
        data = body.get("data") or {}
        for alias, owner, name in ALIAS_RE.findall(query):
            self.fx["graphql"][f"{owner}/{name}".lower()] = data.get(alias)
        return body

    def request(self, method, url):
        r = self.inner.request(method, url)
        rec = {"status": r.status, "headers": {k: v for k, v in r.headers.items() if k == "location"}}
        try:
            rec["text"] = r.body.decode("utf-8")
        except UnicodeDecodeError:
            rec["base64"] = base64.b64encode(r.body).decode("ascii")
        self.fx["http"][f"{method} {url}"] = rec
        return r

    def save(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.fx, f, indent=1, sort_keys=True, ensure_ascii=False)
            f.write("\n")
