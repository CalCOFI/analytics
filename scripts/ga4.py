"""Pull per-product usage from the two CalCOFI GA4 properties.

ONE FILTER PER PRODUCT
----------------------
Every report here is asked of GA4 with the product's own filter
(`product_filter`): its content group, OR its host + page paths. GA4 then counts
the users itself, so a person who came on 40 days of the year, or read 12 pages
in one visit, is ONE user. Summing rows cannot do that: users are not additive
over days, over pages or over products, so a year of daily "active users" added
up is a count of visits, not of people. Sessions, views and events do add up;
users never do.

WHY contentGroup AND NOT app_name
---------------------------------
Every CalCOFI app sets both `content_group` and `app_name` on its gtag config
(calcofi4r::cc_ga_js). Only `content_group` is a BUILT-IN Data API dimension —
`app_name` is an event parameter, which the Data API can only expose as
`customEvent:app_name` after someone registers it as a custom dimension in the
GA4 admin UI, and even then it backfills nothing. contentGroup needs no admin
step and works retroactively, so it is the join key. Products that predate
their tag (or that Quarto/pkgdown render for us) are matched on page path
as well — see `registry.yml`.

Metrics are requested RAW and derived in build.py; never ask GA4 for an average
it would compute over a different denominator than the one shown on the page.
"""

from __future__ import annotations

import datetime as dt
import json
import os

from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    DateRange, Dimension, Filter, FilterExpression, FilterExpressionList,
    Metric, RunReportRequest,
)
from google.oauth2 import service_account

from common import iso_date

# raw metrics pulled for every row; everything shown on the site is derived
# from these in build.py
METRICS = [
    "activeUsers", "newUsers", "sessions", "engagedSessions",
    "screenPageViews", "eventCount", "userEngagementDuration",
]

PAGE_SIZE = 100_000

# GA4 itself did not exist before this date and the Data API hard-rejects any
# earlier start_date with
#   "start_date = ... must be greater than 2015-08-13"
# — a 400, not an empty result, so a backfill that reaches back "far enough to
# be safe" fails the whole run. This is the earliest date the API accepts.
GA4_EPOCH = "2015-08-14"

# the trailing windows the site reports, in days. `p28` is the 28 days before
# `d28`, which is what the "28d change" compares against.
PERIOD_DAYS = {"d28": 28, "d365": 365}


def client() -> BetaAnalyticsDataClient:
    """Auth from the GCP_SA_KEY secret (raw JSON, not a path)."""
    raw = os.environ.get("GCP_SA_KEY", "").strip()
    if not raw:
        raise SystemExit(
            "GCP_SA_KEY is empty — set the repo secret to the service-account "
            "JSON key, and grant that account Viewer on both GA4 properties "
            "(see OPERATIONS.md)."
        )
    creds = service_account.Credentials.from_service_account_info(
        json.loads(raw),
        scopes=["https://www.googleapis.com/auth/analytics.readonly"],
    )
    return BetaAnalyticsDataClient(credentials=creds)


# ── the product filter ───────────────────────────────────────────────────────

def _text(field: str, value: str, match) -> FilterExpression:
    # case_sensitive: GA4 defaults to case-INsensitive, which would let
    # "/saferseafood/" claim "/SaferSeafood/" rows; paths and groups are exact
    return FilterExpression(filter=Filter(
        field_name=field,
        string_filter=Filter.StringFilter(match_type=match, value=value, case_sensitive=True)))


def _any(exprs: list[FilterExpression]) -> FilterExpression:
    if len(exprs) == 1:
        return exprs[0]
    return FilterExpression(or_group=FilterExpressionList(expressions=exprs))


def product_filter(prod: dict) -> FilterExpression:
    """The GA4 filter that claims a registry product's traffic.

    A hit belongs to the product if EITHER leg matches:
      1. contentGroup is one of `content_groups`
      2. pagePath starts with one of `path_prefixes` or equals one of
         `path_exact` — and, when the product names a `host`, on that host only

    GA4 applies it to hits before counting, so a tagged product that matches on
    both legs is still counted once.
    """
    match = Filter.StringFilter.MatchType
    legs: list[FilterExpression] = []

    groups = [g for g in (prod.get("content_groups") or []) if g]
    if groups:
        legs.append(FilterExpression(filter=Filter(
            field_name="contentGroup",
            in_list_filter=Filter.InListFilter(values=groups, case_sensitive=True))))

    paths = ([_text("pagePath", p, match.BEGINS_WITH) for p in (prod.get("path_prefixes") or [])]
             + [_text("pagePath", p, match.EXACT) for p in (prod.get("path_exact") or [])])
    if paths:
        leg = _any(paths)
        if prod.get("host"):
            leg = FilterExpression(and_group=FilterExpressionList(expressions=[
                _text("hostName", prod["host"], match.EXACT), leg]))
        legs.append(leg)

    if not legs:
        raise ValueError(
            f"product '{prod.get('slug')}' has no content_groups, path_prefixes or "
            f"path_exact in registry.yml — nothing would claim its traffic")
    return _any(legs)


# ── running reports ──────────────────────────────────────────────────────────

def run(cli, property_id: str, dimensions: list[str], metrics: list[str],
        start: str | None = None, end: str = "today", *,
        ranges: list[tuple[str, str, str]] | None = None,
        flt: FilterExpression | None = None) -> list[dict]:
    """Run one report, following offset pagination to the end.

    Give either `start` (and `end`) for one date range, or `ranges` as
    (name, start, end) tuples for up to four. With `ranges`, each row carries
    the name of the range it belongs to under `dateRange`.
    """
    if ranges is None:
        ranges = [("", start or GA4_EPOCH, end)]
    # clamp rather than trust the caller: an out-of-range start is a 400 that
    # kills the run, and the only sane response is the earliest legal date
    date_ranges = [DateRange(start_date=max(s, GA4_EPOCH) if s[:1].isdigit() else s,
                             end_date=e, **({"name": n} if n else {}))
                   for n, s, e in ranges]
    names = [n for n, _, _ in ranges]

    out: list[dict] = []
    offset = 0
    while True:
        resp = cli.run_report(RunReportRequest(
            property=f"properties/{property_id}",
            dimensions=[Dimension(name=d) for d in dimensions],
            metrics=[Metric(name=m) for m in metrics],
            date_ranges=date_ranges,
            dimension_filter=flt,
            limit=PAGE_SIZE, offset=offset,
        ))
        # read the column names off the response, not the request: with more
        # than one date range GA4 appends a `dateRange` dimension of its own
        dims = [h.name for h in resp.dimension_headers]
        mets = [h.name for h in resp.metric_headers]
        for row in resp.rows:
            rec = {d: row.dimension_values[i].value for i, d in enumerate(dims)}
            rec.update({m: row.metric_values[i].value for i, m in enumerate(mets)})
            if "date" in rec:
                rec["date"] = iso_date(rec["date"])
            # an unnamed range comes back as "date_range_<index>"
            dr = rec.get("dateRange", "")
            if dr.startswith("date_range_") and dr[11:].isdigit() and int(dr[11:]) < len(names):
                rec["dateRange"] = names[int(dr[11:])]
            out.append(rec)
        offset += len(resp.rows)
        if offset >= resp.row_count or not resp.rows:
            return out


def since(days: int, today: dt.date | None = None) -> str:
    return ((today or dt.date.today()) - dt.timedelta(days=days)).isoformat()


def period_ranges(today: dt.date | None = None) -> list[tuple[str, str, str]]:
    """The trailing windows as (name, start, end), all ending YESTERDAY.

    Today is left out because GA4 has only part of it, and a 28-day figure that
    ends on a partial day is compared against a previous 28 days that does not.
    """
    today = today or dt.date.today()
    end = today - dt.timedelta(days=1)

    def back(n):
        return (today - dt.timedelta(days=n)).isoformat()

    return [
        ("d28", back(PERIOD_DAYS["d28"]), end.isoformat()),
        ("p28", back(2 * PERIOD_DAYS["d28"]), back(PERIOD_DAYS["d28"] + 1)),
        ("d365", back(PERIOD_DAYS["d365"]), end.isoformat()),
    ]


def fetch(cli, property_id: str, flt: FilterExpression | None, backfill: bool,
          detail: bool = True, today: dt.date | None = None) -> dict[str, list[dict]]:
    """Every report the site is built from, for one filter on one property.

    `flt=None` is the whole property. `detail=False` skips the geo and event
    breakdowns, which only product pages show.

    `backfill` widens the daily series to everything GA4 still holds; the daily
    run only re-reads a trailing 35-day window, because GA4 keeps revising the
    last couple of days as late hits arrive. The yearly report always asks for
    every year: it is a handful of rows, and it is what the archive is made of.
    """
    start_ts = GA4_EPOCH if backfill else since(35, today)
    rep = {
        # 1. usage over time
        "daily": run(cli, property_id, ["date"], METRICS, start_ts, flt=flt),
        # 2. calendar years — users de-duplicated by GA4 across the whole year
        "yearly": run(cli, property_id, ["year"], METRICS, GA4_EPOCH, flt=flt),
        # 3. trailing windows — likewise de-duplicated across each window
        "periods": run(cli, property_id, [], METRICS, ranges=period_ranges(today), flt=flt),
    }
    if detail:
        # 4. users over space (GA4 resolves geography server-side; no IPs are
        #    ever exposed to this API)
        rep["geo"] = run(cli, property_id, ["country", "countryId", "region"],
                         ["activeUsers", "sessions"], since(365, today), flt=flt)
        # 5. what people do
        rep["events"] = run(cli, property_id, ["eventName"],
                            ["eventCount", "activeUsers"], since(90, today), flt=flt)
    return rep
