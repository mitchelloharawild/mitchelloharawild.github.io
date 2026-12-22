# pkg.mitchelloharawild.com

A listing of Mitchell O'Hara-Wild's R packages, served at
<https://pkg.mitchelloharawild.com/>. This is the GitHub user site: each
package's own pkgdown workflow deploys its documentation, which GitHub serves
at `/<repo>/` under the same domain. This repo only builds the listing page.

## How it works

A daily GitHub Actions run (`.github/workflows/build.yml`):

1. `scripts/collect.py` reads each package's `DESCRIPTION`, `_pkgdown.yml`,
   README lifecycle badge and logo from GitHub, and CRAN status from
   r-universe. It writes `_data/packages.yml` and `logos/`. Only repos pushed
   to since the last deploy are re-read; the state is kept in the live
   `/hub.json`.
2. `scripts/check.py` checks every package's site and lints its metadata. It
   also writes `latest.json`, the newest CRAN releases, which the home page of
   mitchelloharawild.com reads.
   If nothing changed, the run stops here.
3. `quarto render` builds the site, `scripts/stubs.py` writes redirect
   stubs, and the result is deployed to GitHub Pages.
4. `scripts/report.py` opens or closes issues for failing sites, and opens
   the pull request "hub: proposed changes" for newly discovered packages and
   moved repos.

## Settings

Everything is under `hub:` in `_quarto.yml`:

- `packages`: one entry per listed package, keyed by repo (`ggtime` or
  `owner/repo`). Optional settings are `group`, `lifecycle`, `categories` and
  `listed: false`. Within a section, cards follow the order of these entries.
- `groups`: the sections of the listing, in order.
- `categories`: the GitHub topics used as categories.
- `redirects`: old paths that now point somewhere else.
- `maintainer`: the address used to find your CRAN packages.

To list a new package, merge the hub's pull request. Then give the new entry
a `group`; until it has one, the package appears under "Other".

## Theme

The fonts, navbar, footer and page styles are loaded from
<https://mitchelloharawild.com/theme/>; change them in the mitchelloharawild.com
repo. This hub's own colours, images and listing styles are in `hub.css`.

## Local runs

```sh
pip install -r requirements.txt
python3 scripts/collect.py --refresh     # needs `gh auth login`
python3 scripts/check.py                 # run before pushing a change to hub:
quarto preview
python3 -m unittest discover -s tests
```
