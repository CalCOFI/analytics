# Operations notes

The Google side of this repo cannot be set up from code — it is UI grants and a
key. This is that checklist, plus the things that will confuse you later.

## One-time Google setup

1. **Find the site property's numeric id — and commit it.** GA4 → Admin →
   Property Settings; the ID sits top-right. Put it in `data/registry.yml` under
   `properties.site`, replacing the empty `""` (the apps property, `509537765`,
   is already there), and **push that change** — the workflow reads the
   committed file, not your working copy.

   ⚠️ **GA4 shows three numbers and only one of them works here.** For the
   calcofi.io site stream they are:

   | | value | used by |
   |---|---|---|
   | Measurement ID | `G-0HVK8TDMCF` | the gtag snippet on each site |
   | Stream ID | `4625567227` | nothing in this pipeline |
   | **Property ID** | *what you need* | the Data API, `registry.yml` |

   The Stream ID is the one the Data Streams screen shows you first, and it is
   *not* interchangeable. The Property ID is the `p`-prefixed number in a GA4
   URL (`analytics.google.com/analytics/web/#/p509537765/…`). If you would
   rather not hunt for it, run the **List GA4 properties** workflow (Actions →
   Run workflow): the service account prints every property id it can read,
   which doubles as a check that step 4's Viewer grant landed.

   Until `site` is filled, the daily run finishes **red** with
   `! property 'site' has no id` and the eight calcofi.io products (db-schema,
   docs, workflows, calcofi4r, calcofi4db, db-viz-station, ucla-monitoring-map,
   hypoxia-story) stay empty, while the apps property still publishes normally.

2. **Create a dedicated service account — do not reuse `calcofi-admin@`.**

   ```bash
   gcloud iam service-accounts create calcofi-analytics \
     --project=ucsd-sio-calcofi --display-name="CalCOFI analytics (read-only)"
   gcloud iam service-accounts keys create key.json \
     --iam-account=calcofi-analytics@ucsd-sio-calcofi.iam.gserviceaccount.com \
     --project=ucsd-sio-calcofi
   ```

   **Grant it no IAM roles at all.** GA4 and Sheets access come from *sharing*,
   not from project IAM. `calcofi-admin@` holds `storage.objectAdmin` on three
   buckets, so putting its key in a public repo's Actions secrets would turn any
   workflow-injection bug into a bucket compromise.

3. **Enable the APIs** in `ucsd-sio-calcofi`: `analyticsdata.googleapis.com` and
   `sheets.googleapis.com`.

4. **Grant GA4 access** — in *both* properties: Admin → Property Access
   Management → add `calcofi-analytics@ucsd-sio-calcofi.iam.gserviceaccount.com`
   as **Viewer**. UI only; there is no API for this.

5. **Share the usage-log Sheet** (`1fBUZlq8zIjWjfYROOkgcnWdHSNxIV2TUuZAvzpt75KU`,
   "calcofi.io apps log") with that same address, **Viewer**.
   Note there is a *second* Drive file with the identical title,
   `1VQcfdP3…`, holding the retired 10-column header — it is a decoy and should
   be deleted.

6. **Raise data retention to 14 months** on both properties (Admin → Data
   Settings → Data Retention). Free, one toggle, and it decides how far back the
   first `--backfill` can reach.

7. **Repo secrets** (Settings → Secrets and variables → Actions):
   `GCP_SA_KEY` = the full contents of `key.json`;
   `USAGE_SHEET_ID` = `1fBUZlq8zIjWjfYROOkgcnWdHSNxIV2TUuZAvzpt75KU`.
   Then delete your local `key.json`.

8. **Pages**: Settings → Pages → Source = **GitHub Actions**.

9. **First run**: Actions → "Refresh usage data" → Run workflow, with
   **backfill** ticked. Subsequent runs only re-read 35 days.

   A run goes red if *either* property is unreachable, but the data it did get
   is still committed and published — the commit and build steps run on failure
   by design. So a red first run with real numbers on the site usually means one
   property is misconfigured, not that nothing worked. Read the
   `! property '<name>' … failed:` line for which and why.

   How far back the backfill actually reaches is set by each property's data
   retention (step 6), not by the request: the API accepts no start date earlier
   than **2015-08-14**, and `scripts/ga4.py` clamps to it.

## The yearly archive, and when to backfill it

`static/data/annual/<slug>.csv` holds one row per calendar year, and
`static/data/annual/_properties.csv` one per year for each whole property. Every
run asks GA4 for all years, but `common.merge_annual` only **writes** a row if
its year is still open (the current year, plus the one before it until
January 15) or the file has no row for it yet. A finished year is never
rewritten by the daily run — that is the point: if GA4 later returns less of
2026 than it once did, the 2026 on record must not shrink.

The cost is that a finished year does not pick up a later change to
`data/registry.yml`. After changing what a product claims (a new content-group
alias, a new path prefix), run **Refresh usage data** with **backfill** ticked:
that re-reads every year, and the whole daily series, from whatever GA4 still
holds. Do it soon after the change, not years later — a backfill overwrites the
archived row with what GA4 returns *now*.

Each row's `pulled` column is the day it was last read from GA4.

## ⚠️ The daily trigger is Cloud Scheduler, not GitHub cron

GitHub silently drops most `schedule:` runs on public repos — the same problem
documented in [CalCOFI/uptime](https://github.com/CalCOFI/uptime)'s
OPERATIONS.md. The cron in `refresh.yml` is a fallback; the real trigger is a
Cloud Scheduler job, mirroring `calcofi-uptime-dispatch`:

```bash
gcloud scheduler jobs create http calcofi-analytics-dispatch \
  --project=ucsd-sio-calcofi --location=us-central1 \
  --schedule="17 11 * * *" --time-zone=Etc/UTC \
  --uri=https://api.github.com/repos/CalCOFI/analytics/dispatches \
  --http-method=POST \
  --headers="Authorization=Bearer <PAT>,Accept=application/vnd.github+json,Content-Type=application/json" \
  --message-body='{"event_type":"analytics"}'
```

`<PAT>` is a literal placeholder — substitute a real token. A classic PAT needs
`repo` (or `public_repo`); a fine-grained one needs **Contents: read and write**
*and* `CalCOFI/analytics` in its repository access, so the token that drives
`calcofi-uptime-dispatch` will not work here unless this repo was added to it.

**Verify it, don't assume it.** A bad token fails silently — Cloud Scheduler
records the error and nothing else surfaces:

```bash
gcloud scheduler jobs run calcofi-analytics-dispatch \
  --project=ucsd-sio-calcofi --location=us-central1
# expect a new event=repository_dispatch run within ~15s:
gh run list -R CalCOFI/analytics -L 3 --json databaseId,event,name
# and if not, the reason:
gcloud logging read \
  'resource.type="cloud_scheduler_job" AND resource.labels.job_id="calcofi-analytics-dispatch"' \
  --project=ucsd-sio-calcofi --limit=3 \
  --format="value(timestamp, severity, jsonPayload.status, httpRequest.status)"
```

The two failures look alike in the job status but mean opposite things:

| log line | meaning | fix |
|---|---|---|
| `UNAUTHENTICATED` `401` | no valid token in the header — e.g. `<PAT>` pasted literally | set a real token (below) |
| `PERMISSION_DENIED` `403` | the token IS valid, but is not allowed to dispatch **this repo** | grant it access to `CalCOFI/analytics` |

A 403 is almost always a fine-grained PAT scoped to another repo: it
authenticates across the org but only acts on the repos in its access list, so
the token behind `calcofi-uptime-dispatch` works there and 403s here. Add
`CalCOFI/analytics` to that token's repository access with **Contents: read and
write**, or use a classic PAT with `repo` / `public_repo`, which needs no
per-repo step. (If `calcofi-uptime-dispatch` is still succeeding with the same
token, org SAML is not the cause — it is repo access.)

Set or replace the token with:

```bash
gcloud scheduler jobs update http calcofi-analytics-dispatch \
  --project=ucsd-sio-calcofi --location=us-central1 \
  --update-headers="Authorization=Bearer <real-token>"
```

**If the numbers look frozen, that job is the first place to check.** The site
footer stamps "data as of …" and turns warn-colored past 48 hours precisely so a
dead scheduler is visible on the page instead of quietly showing stale figures.

## Why refresh.yml builds and deploys itself

A push made with `GITHUB_TOKEN` does not trigger `on: push` workflows, and
`[skip ci]` in a commit message suppresses them too. So the tempting split —
"refresh commits, pages.yml deploys" — silently never deploys. `db-viz-station`
has exactly this bug today. Keep fetch → commit → build → deploy in one workflow.

## Adding or renaming a product

1. Add it to `data/registry.yml` (`slug`, `property`, `content_groups`,
   `path_prefixes`). A product with no check on status.calcofi.io also needs
   `status: false`, or its page links to a status history that does not exist.
2. Make sure the product actually emits that content group — Shiny apps get it
   from `calcofi4r::cc_ga_head()`, static sites from `snippets/gtag-site.html`.
3. Add `usage: <slug>` to its card in
   `CalCOFI.github.io/_data/products.yml`, and keep `uptime: <slug>` matching
   `CalCOFI/uptime`'s `.upptimerc.yml`. The three slugs are meant to be the
   same string.
4. `python3 scripts/build.py` regenerates the page stub; commit it.

**Renaming a slug breaks the published link** from calcofi.io until that repo is
updated too, and starts a fresh CSV — the old file keeps the old history under
the old name. Prefer adding an alias in `content_groups` over renaming.
