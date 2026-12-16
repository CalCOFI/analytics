"""Daily entry point: GA4 → CSVs → (Sheet → CSVs) → Hugo data → page stubs.

    GCP_SA_KEY=... USAGE_SHEET_ID=... python3 scripts/refresh.py [--backfill]

Attribution happens in GA4, once per product: every report is asked with the
product's own filter (`ga4.product_filter`, from data/registry.yml), so GA4
counts each person once however many days or pages they came for. Nothing here
adds user counts up — see the note at the top of ga4.py.

What is written, per product, under static/data/:
  daily/<slug>.csv     accumulated by date           (upsert)
  annual/<slug>.csv    one row per calendar year     (archive: closed years are kept)
  periods/<slug>.csv   last 28 / previous 28 / last 365 days   (replaced each run)
  geo/<slug>.csv       last 365 days by country and region     (replaced each run)
  events/<slug>.csv    last 90 days by event                   (replaced each run)
and the same daily-less totals for each whole property in
annual/_properties.csv and periods/_properties.csv.
"""

from __future__ import annotations

import datetime as dt
import os
import sys

import ga4
from common import DATA, load_registry, merge_annual, upsert_csv, write_csv

DAILY_FIELDS = ["date"] + ga4.METRICS
ANNUAL_FIELDS = ["year"] + ga4.METRICS + ["pulled"]
PERIOD_FIELDS = ["period", "start", "end"] + ga4.METRICS
GEO_FIELDS = ["country", "countryId", "region", "activeUsers", "sessions"]
EVENT_FIELDS = ["eventName", "eventCount", "activeUsers"]

# below this many active users a region row is folded into "Other": GA4 already
# thresholds small cells, and a named region with a handful of users says more
# about one person than about usage
MIN_REGION_USERS = 10


def collapse(rows: list[dict], keys: list[str], metrics: list[str]) -> list[dict]:
    """Sum metrics over duplicate key tuples, and tidy the numbers GA4 sends as text."""
    acc: dict[tuple, dict] = {}
    for r in rows:
        k = tuple(r.get(x, "") for x in keys)
        cur = acc.setdefault(k, {**{x: r.get(x, "") for x in keys},
                                 **{m: 0.0 for m in metrics}})
        for m in metrics:
            try:
                cur[m] += float(r.get(m) or 0)
            except ValueError:
                pass
    for v in acc.values():
        for m in metrics:
            v[m] = int(v[m]) if float(v[m]).is_integer() else round(v[m], 2)
    return list(acc.values())


def fold_small_regions(geo: list[dict], floor: int = MIN_REGION_USERS) -> list[dict]:
    """Small-cell suppression, on top of GA4's own.

    A named region carrying a handful of users describes a person more than it
    describes usage, so it is renamed "Other" and summed with its country's
    other small regions.
    """
    geo = collapse(geo, ["country", "countryId", "region"], ["activeUsers", "sessions"])
    for g in geo:
        if g.get("region") and float(g.get("activeUsers") or 0) < floor:
            g["region"] = "Other"
    return collapse(geo, ["country", "countryId", "region"], ["activeUsers", "sessions"])


def period_rows(rows: list[dict], today: dt.date) -> list[dict]:
    """One row per trailing window, with its dates — zeros where GA4 sent none.

    GA4 omits a date range that has no data at all, and "no row" must not be
    read downstream as "not pulled": a product nobody visited in 28 days had
    0 users, exactly.
    """
    got = {r.get("dateRange", ""): r for r in collapse(rows, ["dateRange"], ga4.METRICS)}
    out = []
    for name, start, end in ga4.period_ranges(today):
        r = got.get(name, {m: 0 for m in ga4.METRICS})
        out.append({"period": name, "start": start, "end": end,
                    **{m: r.get(m, 0) for m in ga4.METRICS}})
    return out


def store(rep: dict, slug: str, today: dt.date, backfill: bool) -> None:
    """Write one product's reports. Each file's write rule is in the module docstring."""
    upsert_csv(DATA / "daily" / f"{slug}.csv",
               collapse(rep["daily"], ["date"], ga4.METRICS), ["date"], DAILY_FIELDS)
    merge_annual(DATA / "annual" / f"{slug}.csv",
                 collapse(rep["yearly"], ["year"], ga4.METRICS), ["year"], ANNUAL_FIELDS,
                 today=today, force=backfill)
    write_csv(DATA / "periods" / f"{slug}.csv", period_rows(rep["periods"], today), PERIOD_FIELDS)
    geo = sorted(fold_small_regions(rep["geo"]),
                 key=lambda g: (g["country"], g["countryId"], g["region"]))
    write_csv(DATA / "geo" / f"{slug}.csv", geo, GEO_FIELDS)
    ev = sorted(collapse(rep["events"], ["eventName"], ["eventCount", "activeUsers"]),
                key=lambda e: e["eventName"])
    write_csv(DATA / "events" / f"{slug}.csv", ev, EVENT_FIELDS)


def store_property(rep: dict, name: str, today: dt.date, backfill: bool) -> None:
    """Whole-property totals: the only honest "everything" figure.

    Product totals cannot be added into one — a person who opens two products is
    one user of the property and two of the sum.
    """
    merge_annual(DATA / "annual" / "_properties.csv",
                 [{"property": name, **r} for r in collapse(rep["yearly"], ["year"], ga4.METRICS)],
                 ["property", "year"], ["property"] + ANNUAL_FIELDS,
                 today=today, force=backfill)
    upsert_csv(DATA / "periods" / "_properties.csv",
               [{"property": name, **r} for r in period_rows(rep["periods"], today)],
               ["property", "period"], ["property"] + PERIOD_FIELDS)


def main() -> int:
    backfill = "--backfill" in sys.argv
    today = dt.date.today()
    reg = load_registry()
    props = reg["properties"]

    cli = ga4.client()
    failed = []
    for name, pid in props.items():
        if not pid:
            print(f"! property '{name}' has no id in registry.yml — skipped. "
                  f"Its products will show no data; see OPERATIONS.md step 1.",
                  file=sys.stderr)
            failed.append(name)
            continue
        done = 0
        try:
            store_property(ga4.fetch(cli, pid, None, backfill, detail=False, today=today),
                           name, today, backfill)
            for prod in reg["products"]:
                if prod.get("property") != name:
                    continue
                rep = ga4.fetch(cli, pid, ga4.product_filter(prod), backfill, today=today)
                store(rep, prod["slug"], today, backfill)
                done += 1
        except Exception as e:
            # one property being misconfigured (wrong id, Viewer not granted)
            # must not cost the other its daily pull — carry on and go red at
            # the end, with the commit step still running on failure. Products
            # already stored for this property keep what was just written.
            print(f"! property '{name}' ({pid}) failed after {done} products: {e}",
                  file=sys.stderr)
            # the overwhelmingly common cause: GA4 shows three numbers and only
            # one of them is the property id
            print(f"  NOTE: '{pid}' must be the numeric PROPERTY id — not the "
                  f"Stream ID, and not the G-… Measurement ID. Run the "
                  f"'List GA4 properties' workflow to see the ids this service "
                  f"account can read.", file=sys.stderr)
            failed.append(name)
            continue
        print(f"  {name}: {done} products", file=sys.stderr)

    # ── request counts from the Caddy access logs ─────────────────────────────
    # GA4 cannot see erddap or storage: their traffic is curl/R/Python pulling
    # .csv/.nc/parquet, which runs no JavaScript. The server aggregates its own
    # access logs nightly to a public JSON (no IPs, no user agents — see
    # CalCOFI/server scripts/caddy_usage.py); fetch it and keep it as a series
    # alongside, never blended into, the page-view numbers.
    import requests_log
    try:
        n = requests_log.fetch_and_store(reg)
        print(f"  caddy: {n} host-days", file=sys.stderr)
    except Exception as e:
        # a stale summary is not worth failing the GA4 pull over
        print(f"! caddy usage fetch failed: {e}", file=sys.stderr)

    sheet_id = os.environ.get("USAGE_SHEET_ID", "").strip()
    if sheet_id:
        import sheet
        tab = next((p["sheet_tab"] for p in reg["products"] if p.get("sheet_tab")), None)
        if tab:
            print(f"  sheet: {sheet.summarize(sheet_id, tab)}", file=sys.stderr)
    else:
        print("! USAGE_SHEET_ID unset — skipping the db-viz-hex query log", file=sys.stderr)

    import build
    s = build.build()
    print(f"built {s['n_products']} products, {s['totals_28d']['activeUsers']:.0f} "
          f"active users in 28d", file=sys.stderr)

    if failed:
        # whatever was pulled is already written and will still be committed
        # (the commit step runs on failure); exiting non-zero is what makes a
        # half-configured pipeline visible instead of quietly partial
        print(f"! incomplete: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
