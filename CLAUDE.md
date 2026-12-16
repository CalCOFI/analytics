# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

The source of <https://calcofi.io/analytics/>: a Hugo site showing usage of every CalCOFI app, site and
service, refreshed daily from two GA4 properties, one Google Sheet and the server's Caddy request summary.
`README.md` covers the privacy guarantees and design rationale; `OPERATIONS.md` covers the Google/GCP setup,
the Cloud Scheduler trigger and how to add a product. Read those before changing the pipeline or the workflows.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate   # system python3 has no PyYAML; .venv is git-ignored
pip install -r scripts/requirements.txt

python -m unittest discover -s tests -v                  # all tests: no network, no credentials
python -m unittest tests.test_pipeline.Archive -v        # one class
python -m unittest tests.test_pipeline.Archive.test_a_closed_year_is_never_overwritten

python scripts/build.py       # CSVs → data/usage/*.json + content/products/*.md; needs no credentials
hugo server                   # http://localhost:1313/analytics/
hugo --gc --minify            # what CI runs (Hugo extended 0.163.3, pinned in both workflows)

# real pull (needs the service-account key and Sheet id from OPERATIONS.md)
GCP_SA_KEY="$(cat key.json)" USAGE_SHEET_ID=... python scripts/refresh.py [--backfill]
GCP_SA_KEY="$(cat key.json)" python scripts/list_properties.py   # which GA4 property ids the SA can read
```

There is no linter. `refresh.yml` runs the tests before the pull, and a failure stops the pull. The GA4 calls
themselves cannot be exercised without the key, so tests drive `ga4.run` through a fake client
(`tests/test_pipeline.py`) and evaluate the product filter with a small interpreter of GA4's filter
expressions. Pass `today` into anything date-dependent rather than reading the clock in a test.

`hugo` prints two known warnings (no section layout for `products`, `.Site.Data` deprecated); neither is a
failure.

## Pipeline

```
ga4.py ─────────┐
requests_log.py ├─ refresh.py ─→ static/data/**.csv ─→ build.py ─→ data/usage/<slug>.json ─→ layouts/ ─→ site
sheet.py ───────┘                                                  data/usage_summary.json
                                                                   content/products/<slug>.md
```

- **`data/registry.yml` is the only hand-edited data file.** Everything under `static/data/`, `data/usage/`,
  `data/usage_summary.json` and `content/products/` is generated and committed by `calcofi-bot`.
- `refresh.py` is the daily entry point. For each property it pulls the whole-property totals, then one set of
  reports per product (`ga4.fetch` with that product's `ga4.product_filter`), and writes them with `store`. It
  then calls `requests_log`, `sheet` and `build` in turn. A daily run is about 130 GA4 requests.
- `build.py` turns CSVs into the JSON Hugo reads as `.Site.Data.usage.<slug>` and `.Site.Data.usage_summary`,
  and rewrites one page stub per registry product. It must keep working with no CSVs at all, so that every
  `/analytics/<slug>/` link from calcofi.io resolves before data exists.
- `layouts/products/single.html` renders a product; `layouts/index.html` the ranked table and the by-year
  tables; `layouts/index.json` a slug manifest other repos can check links against.

What `refresh.py` writes under `static/data/`, and how:

| file | holds | write rule |
|---|---|---|
| `daily/<slug>.csv` | one row per day | upsert by `date`; trailing 35 days re-read each run |
| `annual/<slug>.csv`, `annual/_properties.csv` | one row per calendar year | `merge_annual`: finished years are never rewritten |
| `periods/<slug>.csv`, `periods/_properties.csv` | last 28, previous 28, last 365 days | replaced each run |
| `geo/<slug>.csv`, `events/<slug>.csv` | last 365 / 90 days | replaced each run |
| `requests/`, `hex_log/` | Caddy and Sheet summaries | upsert |

## Rules that are easy to break

**Users are not additive**
- A person active on 20 days is 20 in a sum of daily users and 1 in the truth. Every user figure for a window
  or a year must come from a row GA4 de-duplicated itself (`periods/`, `annual/`), never from adding rows up.
  That applies across days, pages and products. Sessions, views and events do add up.
- `build.totals` (a sum of daily rows) is only the fallback for a product with no `periods/` file yet; the
  JSON marks which was used with `users_exact`.
- A whole-property row is the only figure that counts a person once across products. The two properties
  cannot be de-duplicated against each other.

**Attribution (`ga4.product_filter`)**
- A hit belongs to a product by `contentGroup ∈ content_groups`, OR by `host` + `path_prefixes` /
  `path_exact`. Both legs go into one GA4 filter, so a hit matching both is counted once. Do not go back to
  pulling property-wide rows and matching them in Python: that needs users summed over pages.
- Matching is case-sensitive on purpose (`case_sensitive=True`); GA4's default is not.
- A product's `property` follows the measurement id its tag sends to, not the host it is served from:
  `explore` and `db-query` live on calcofi.io but report to `apps`.

**The yearly archive (`common.merge_annual`)**
- A finished year's row is written once and then left alone, so the archive survives GA4 expiring or
  truncating its copy. Only `--backfill` overwrites finished years, which is what a registry change needs.
- Do not replace `merge_annual` with `upsert_csv` for these files.

**Dates and metrics**
- Dates are ISO strings compared lexically everywhere. `ga4.run` and `upsert_csv` both normalize GA4's
  `YYYYMMDD` (`common.iso_date`); a raw value sorts above every ISO date and silently empties the windows.
- Request raw metrics and derive in `build.derive`. Sum first, then divide; never average an average.
- Server request counts (`request_host` products) stay in their own key and figure. Never add them to page
  views.
- The "mostly automated" rule lives in `build.is_mostly_automated` only; templates read the
  `mostly_automated` flag.

**Privacy (`sheet.py`, `refresh.py`)**
- Only aggregates are published. `sheet.py` drops the `PII` columns at read time and asserts none reach a
  written file; keep that assertion on any new output.
- Regions under `MIN_REGION_USERS` fold into "Other" (`refresh.fold_small_regions`); free-text params publish
  the top 20 only.

**Workflows**
- `refresh.yml` does test → fetch → commit → build → deploy in one workflow on purpose: a `GITHUB_TOKEN` push
  does not trigger `pages.yml`. Do not split it and do not add `[skip ci]`.
- `refresh.py` exits 1 when a property fails but has already written what it got; the commit, build and
  deploy steps run with `always()` so partial data still publishes. A red run with fresh numbers is by design.
- `pages.yml` ignores pushes that touch only `static/data/**`, `data/usage/**` or `content/products/**`.
- The bot commits `data: refresh usage from GA4` to `main` daily, so `git pull --rebase` before pushing.
- A local `build.py` run restamps `data/usage_summary.json` (`generated`). Revert that churn unless the change
  is meant to ship it, e.g. a new product's stub and JSON.

## Front end

- Charts are inline SVG built by Hugo partials (`chart-area`, `chart-bars`, `sparkline`, `stat-tile`); there
  is no chart library. One hue throughout, with a `<details class="table-twin">` beside each chart.
- `assets/js/app.js` is the only client code: tooltips from any `data-tip` attribute via one delegated
  listener, sorting for `table.sortable` (`data-sort` on headers, `data-v` on cells), the Leaflet map, and the
  footer staleness stamp (`stale_hours` in `hugo.toml`).
- The map is Leaflet circles over CARTO's vector GL style, drawn by maplibre-gl-leaflet (versions in
  `hugo.toml`). CARTO's raster PNG tiles need an API key since 2026-09; do not go back to `L.tileLayer`.
- The site is served under `/analytics/`, so build every internal URL with `relURL`.
- `layouts/partials/head.html` is the calcofi.io `brand/v2/head.html` block verbatim, and its gtag block is
  byte-identical to `snippets/gtag-site.html`, which other CalCOFI sites copy. Change the snippet and the
  partial together, and only `content_group` should differ between sites.

## Cross-repo contracts

- A product `slug` is the same string as `usage:` in `CalCOFI.github.io/_data/products.yml` and the uptime
  slug in `CalCOFI/uptime`. Renaming one breaks the calcofi.io link and orphans the CSV history; add an alias
  to `content_groups` instead.
  `home` is the exception: it has no card and no uptime check, hence `status: false`.
- Content groups are emitted by `calcofi4r::cc_ga_head()` / `cc_ga_js()` / `cc_ga_html()` in the apps and by
  `snippets/gtag-site.html` in static sites.
- Request counts come from `https://file.calcofi.io/_usage/requests.json`, written nightly by
  `CalCOFI/server` `scripts/caddy_usage.py`.
- The db-viz-hex query log Sheet has the columns of `calcofi4r::cc_log_header()`.

## Commits

Subjects use a short prefix: `feat:`, `fix(ci):`, `docs(ops):`, `config:` or `registry:` for registry edits.
