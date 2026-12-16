"""Unit tests for the pipeline's rules. No network, no credentials, no clock.

    python -m unittest discover -s tests -v

Each test pins one rule with a small synthetic fixture. `today` is always
passed in, so nothing here depends on the day it runs.
"""

from __future__ import annotations

import csv
import datetime as dt
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import build        # noqa: E402
import common       # noqa: E402
import ga4          # noqa: E402
import refresh      # noqa: E402
from google.analytics.data_v1beta.types import (  # noqa: E402
    DimensionHeader, DimensionValue, Filter, MetricHeader, MetricValue, Row,
    RunReportResponse,
)

TODAY = dt.date(2026, 12, 16)


def rows_of(path: pathlib.Path) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def claims(expr, hit: dict) -> bool:
    """Evaluate a GA4 FilterExpression against one hit, the way GA4 would."""
    if expr.or_group.expressions:
        return any(claims(e, hit) for e in expr.or_group.expressions)
    if expr.and_group.expressions:
        return all(claims(e, hit) for e in expr.and_group.expressions)
    f = expr.filter
    value = hit.get(f.field_name, "")
    if f.in_list_filter.values:
        assert f.in_list_filter.case_sensitive
        return value in f.in_list_filter.values
    sf = f.string_filter
    assert sf.case_sensitive, "GA4 defaults to case-insensitive; paths must not"
    if sf.match_type == Filter.StringFilter.MatchType.BEGINS_WITH:
        return value.startswith(sf.value)
    if sf.match_type == Filter.StringFilter.MatchType.EXACT:
        return value == sf.value
    raise AssertionError(f"unexpected match type {sf.match_type}")


class FakeClient:
    """Stands in for BetaAnalyticsDataClient: replays responses, records requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def run_report(self, request):
        self.requests.append(request)
        return self.responses.pop(0)


def response(dims: list[str], mets: list[str], rows: list[tuple], row_count=None):
    return RunReportResponse(
        dimension_headers=[DimensionHeader(name=d) for d in dims],
        metric_headers=[MetricHeader(name=m) for m in mets],
        rows=[Row(dimension_values=[DimensionValue(value=v) for v in r[:len(dims)]],
                  metric_values=[MetricValue(value=v) for v in r[len(dims):]])
              for r in rows],
        row_count=len(rows) if row_count is None else row_count)


# ── attribution ──────────────────────────────────────────────────────────────

class ProductFilter(unittest.TestCase):
    TAGGED = {"slug": "db-schema", "content_groups": ["db-schema"],
              "host": "calcofi.io", "path_prefixes": ["/db-schema/", "/schema/"]}

    def test_content_group_claims_a_hit_on_any_host(self):
        f = ga4.product_filter(self.TAGGED)
        self.assertTrue(claims(f, {"contentGroup": "db-schema", "hostName": "localhost",
                                   "pagePath": "/"}))

    def test_path_prefix_claims_an_untagged_hit_on_its_host(self):
        f = ga4.product_filter(self.TAGGED)
        self.assertTrue(claims(f, {"contentGroup": "(not set)", "hostName": "calcofi.io",
                                   "pagePath": "/schema/tables.html"}))

    def test_path_prefix_on_another_host_is_not_claimed(self):
        f = ga4.product_filter(self.TAGGED)
        self.assertFalse(claims(f, {"contentGroup": "", "hostName": "erddap.calcofi.io",
                                    "pagePath": "/db-schema/"}))

    def test_unrelated_hit_is_not_claimed(self):
        f = ga4.product_filter(self.TAGGED)
        self.assertFalse(claims(f, {"contentGroup": "docs", "hostName": "calcofi.io",
                                    "pagePath": "/docs/"}))

    def test_no_host_means_the_path_matches_on_every_host(self):
        f = ga4.product_filter({"slug": "oceano", "content_groups": ["oceano"],
                                "path_prefixes": ["/oceano/"]})
        self.assertTrue(claims(f, {"contentGroup": "", "hostName": "app.calcofi.io",
                                   "pagePath": "/oceano/"}))

    def test_path_only_product_needs_no_content_group(self):
        f = ga4.product_filter({"slug": "docs", "content_groups": [],
                                "host": "calcofi.io", "path_prefixes": ["/docs/"]})
        self.assertTrue(claims(f, {"hostName": "calcofi.io", "pagePath": "/docs/api.html"}))
        self.assertFalse(claims(f, {"hostName": "calcofi.io", "pagePath": "/"}))

    def test_path_exact_claims_that_page_and_nothing_under_it(self):
        f = ga4.product_filter({"slug": "home", "host": "calcofi.io", "path_exact": ["/"]})
        self.assertTrue(claims(f, {"hostName": "calcofi.io", "pagePath": "/"}))
        self.assertFalse(claims(f, {"hostName": "calcofi.io", "pagePath": "/docs/"}))

    def test_paths_are_case_sensitive(self):
        f = ga4.product_filter({"slug": "saferseafood", "path_prefixes": ["/SaferSeafood/"]})
        self.assertTrue(claims(f, {"pagePath": "/SaferSeafood/"}))
        self.assertFalse(claims(f, {"pagePath": "/saferseafood/"}))

    def test_a_product_that_claims_nothing_is_an_error(self):
        with self.assertRaises(ValueError):
            ga4.product_filter({"slug": "empty", "content_groups": []})

    def test_every_registry_product_has_a_filter(self):
        for prod in common.products():
            ga4.product_filter(prod)


# ── reports ──────────────────────────────────────────────────────────────────

class Run(unittest.TestCase):
    def test_date_is_returned_as_iso(self):
        cli = FakeClient(response(["date"], ["sessions"], [("20260728", "4")]))
        self.assertEqual(ga4.run(cli, "1", ["date"], ["sessions"], "2026-07-01"),
                         [{"date": "2026-07-28", "sessions": "4"}])

    def test_start_before_ga4_existed_is_clamped(self):
        cli = FakeClient(response(["date"], ["sessions"], []))
        ga4.run(cli, "1", ["date"], ["sessions"], "2001-01-01")
        self.assertEqual(cli.requests[0].date_ranges[0].start_date, ga4.GA4_EPOCH)

    def test_pagination_follows_row_count(self):
        cli = FakeClient(response(["year"], ["sessions"], [("2025", "1")], row_count=2),
                         response(["year"], ["sessions"], [("2026", "2")], row_count=2))
        got = ga4.run(cli, "1", ["year"], ["sessions"], "2025-01-01")
        self.assertEqual([r["year"] for r in got], ["2025", "2026"])
        self.assertEqual(cli.requests[1].offset, 1)

    def test_named_date_ranges_label_their_rows(self):
        cli = FakeClient(response(["dateRange"], ["activeUsers"], [("d28", "7"), ("d365", "90")]))
        got = ga4.run(cli, "1", [], ["activeUsers"], ranges=ga4.period_ranges(TODAY))
        self.assertEqual({r["dateRange"]: r["activeUsers"] for r in got},
                         {"d28": "7", "d365": "90"})
        self.assertEqual([d.name for d in cli.requests[0].date_ranges], ["d28", "p28", "d365"])

    def test_unnamed_date_range_indexes_map_back_to_names(self):
        cli = FakeClient(response(["dateRange"], ["activeUsers"],
                                  [("date_range_0", "7"), ("date_range_2", "90")]))
        got = ga4.run(cli, "1", [], ["activeUsers"], ranges=ga4.period_ranges(TODAY))
        self.assertEqual([r["dateRange"] for r in got], ["d28", "d365"])

    def test_filter_is_sent_with_the_request(self):
        cli = FakeClient(response(["year"], ["sessions"], []))
        flt = ga4.product_filter({"slug": "docs", "host": "calcofi.io", "path_prefixes": ["/docs/"]})
        ga4.run(cli, "1", ["year"], ["sessions"], "2026-01-01", flt=flt)
        self.assertTrue(claims(cli.requests[0].dimension_filter,
                               {"hostName": "calcofi.io", "pagePath": "/docs/x"}))


class Periods(unittest.TestCase):
    def test_windows_end_yesterday_and_do_not_overlap(self):
        self.assertEqual(ga4.period_ranges(TODAY), [
            ("d28", "2026-11-18", "2026-12-15"),
            ("p28", "2026-10-21", "2026-11-17"),
            ("d365", "2025-12-16", "2026-12-15"),
        ])

    def test_each_window_has_the_length_its_name_says(self):
        span = {n: (dt.date.fromisoformat(e) - dt.date.fromisoformat(s)).days + 1
                for n, s, e in ga4.period_ranges(TODAY)}
        self.assertEqual(span, {"d28": 28, "p28": 28, "d365": 365})

    def test_a_window_ga4_omits_is_written_as_zero(self):
        got = refresh.period_rows([{"dateRange": "d365", "activeUsers": "12", "sessions": "30"}], TODAY)
        self.assertEqual([r["period"] for r in got], ["d28", "p28", "d365"])
        self.assertEqual(got[0]["activeUsers"], 0)
        self.assertEqual(got[2]["activeUsers"], 12)
        self.assertEqual(got[2]["start"], "2025-12-16")


# ── files ────────────────────────────────────────────────────────────────────

class Csv(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, name: str, text: str) -> pathlib.Path:
        p = self.dir / name
        p.write_text(text)
        return p

    def test_upsert_replaces_a_day_and_keeps_the_rest(self):
        p = self.write("d.csv", "date,sessions\n2026-07-01,1\n2026-07-02,2\n")
        common.upsert_csv(p, [{"date": "2026-07-02", "sessions": 9}], ["date"], ["date", "sessions"])
        self.assertEqual(rows_of(p), [{"date": "2026-07-01", "sessions": "1"},
                                      {"date": "2026-07-02", "sessions": "9"}])

    # regression: the first pull wrote YYYYMMDD, which sorted after every ISO
    # date, was plotted last and fell in no 28-day window
    def test_upsert_rewrites_raw_dates_as_iso_in_order(self):
        p = self.write("d.csv", "date,sessions\n2026-07-20,3\n20260701,1\n")
        common.upsert_csv(p, [], ["date"], ["date", "sessions"])
        self.assertEqual(rows_of(p), [{"date": "2026-07-01", "sessions": "1"},
                                      {"date": "2026-07-20", "sessions": "3"}])

    def test_upsert_prefers_the_iso_row_when_a_day_is_spelled_both_ways(self):
        p = self.write("d.csv", "date,sessions\n2026-07-27,8\n20260727,12\n")
        common.upsert_csv(p, [], ["date"], ["date", "sessions"])
        self.assertEqual(rows_of(p), [{"date": "2026-07-27", "sessions": "8"}])

    def test_write_csv_drops_rows_that_left_the_window(self):
        p = self.write("geo.csv", "country,activeUsers\nChile,3\nPeru,2\n")
        common.write_csv(p, [{"country": "Chile", "activeUsers": 4}], ["country", "activeUsers"])
        self.assertEqual(rows_of(p), [{"country": "Chile", "activeUsers": "4"}])


class Archive(unittest.TestCase):
    FIELDS = ["year", "activeUsers", "pulled"]

    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.dir / "a.csv"
        self.path.write_text("year,activeUsers,pulled\n2025,900,2026-02-01\n2026,400,2026-12-15\n")

    def merge(self, rows, today=TODAY, force=False):
        common.merge_annual(self.path, rows, ["year"], self.FIELDS, today=today, force=force)
        return {r["year"]: r for r in rows_of(self.path)}

    def test_the_open_year_is_updated_and_stamped(self):
        got = self.merge([{"year": "2026", "activeUsers": 412}])
        self.assertEqual(got["2026"], {"year": "2026", "activeUsers": "412", "pulled": "2026-12-16"})

    # the reason the archive exists: GA4 returning less of a past year than it
    # once did must not shrink the number already on record
    def test_a_closed_year_is_never_overwritten(self):
        got = self.merge([{"year": "2025", "activeUsers": 30}])
        self.assertEqual(got["2025"], {"year": "2025", "activeUsers": "900", "pulled": "2026-02-01"})

    def test_a_closed_year_missing_from_the_archive_is_added(self):
        got = self.merge([{"year": "2024", "activeUsers": 55}])
        self.assertEqual(got["2024"]["activeUsers"], "55")

    def test_a_year_ga4_no_longer_returns_is_kept(self):
        self.assertEqual(set(self.merge([{"year": "2026", "activeUsers": 1}])), {"2025", "2026"})

    def test_last_year_stays_open_through_the_january_grace(self):
        got = self.merge([{"year": "2026", "activeUsers": 500}], today=dt.date(2027, 1, 15))
        self.assertEqual(got["2026"]["activeUsers"], "500")
        got = self.merge([{"year": "2026", "activeUsers": 3}], today=dt.date(2027, 1, 16))
        self.assertEqual(got["2026"]["activeUsers"], "500")

    def test_backfill_overwrites_a_closed_year(self):
        got = self.merge([{"year": "2025", "activeUsers": 950}], force=True)
        self.assertEqual(got["2025"]["activeUsers"], "950")

    def test_a_row_that_is_not_a_year_is_ignored(self):
        self.assertNotIn("(other)", self.merge([{"year": "(other)", "activeUsers": 5}]))

    def test_properties_share_a_file_keyed_by_property_and_year(self):
        p = self.dir / "p.csv"
        fields = ["property", "year", "activeUsers", "pulled"]
        common.merge_annual(p, [{"property": "site", "year": "2026", "activeUsers": 10}],
                            ["property", "year"], fields, today=TODAY)
        common.merge_annual(p, [{"property": "apps", "year": "2026", "activeUsers": 4}],
                            ["property", "year"], fields, today=TODAY)
        self.assertEqual([(r["property"], r["activeUsers"]) for r in rows_of(p)],
                         [("apps", "4"), ("site", "10")])


class Privacy(unittest.TestCase):
    def test_small_regions_fold_into_other_and_sum(self):
        got = refresh.fold_small_regions([
            {"country": "Chile", "countryId": "CL", "region": "Valparaiso", "activeUsers": "4", "sessions": "5"},
            {"country": "Chile", "countryId": "CL", "region": "Biobio", "activeUsers": "3", "sessions": "3"},
            {"country": "Chile", "countryId": "CL", "region": "Santiago", "activeUsers": "25", "sessions": "40"},
        ])
        self.assertEqual({g["region"]: g["activeUsers"] for g in got}, {"Other": 7, "Santiago": 25})

    def test_a_region_at_the_floor_keeps_its_name(self):
        got = refresh.fold_small_regions([
            {"country": "Peru", "countryId": "PE", "region": "Lima", "activeUsers": "10", "sessions": "10"}])
        self.assertEqual(got[0]["region"], "Lima")


# ── what the pages show ──────────────────────────────────────────────────────

class Build(unittest.TestCase):
    def test_ratios_divide_summed_metrics(self):
        t = build.totals([
            {"activeUsers": 2, "sessions": 4, "engagedSessions": 1, "screenPageViews": 6,
             "userEngagementDuration": 100},
            {"activeUsers": 2, "sessions": 6, "engagedSessions": 4, "screenPageViews": 2,
             "userEngagementDuration": 300},
        ])
        self.assertEqual(t["engagedSessionRate"], 0.5)        # 5 / 10, not mean(0.25, 0.67)
        self.assertEqual(t["avgEngagementSeconds"], 100.0)    # 400 / 4
        self.assertEqual(t["viewsPerUser"], 2.0)

    def test_no_traffic_derives_zero_not_an_error(self):
        self.assertEqual(build.derive({})["engagedSessionRate"], 0)

    def test_mostly_automated_needs_volume_and_low_engagement(self):
        self.assertTrue(build.is_mostly_automated({"activeUsers": 20, "engagedSessionRate": 0.09}))
        self.assertFalse(build.is_mostly_automated({"activeUsers": 19, "engagedSessionRate": 0.0}))
        self.assertFalse(build.is_mostly_automated({"activeUsers": 500, "engagedSessionRate": 0.10}))

    def test_periods_are_keyed_by_name_with_their_dates(self):
        per = build.periods([{"period": "d365", "start": "2025-12-16", "end": "2026-12-15",
                              "activeUsers": "40", "sessions": "100", "engagedSessions": "60"}])
        self.assertEqual(per["d365"]["activeUsers"], 40)
        self.assertEqual(per["d365"]["engagedSessionRate"], 0.6)
        self.assertEqual(per["d365"]["start"], "2025-12-16")

    def test_annual_is_newest_first_and_flags_the_year_in_progress(self):
        got = build.annual([{"year": "2025", "activeUsers": "9"},
                            {"year": "2026", "activeUsers": "4"}], TODAY)
        self.assertEqual([(y["year"], y["partial"]) for y in got], [("2026", True), ("2025", False)])

    def test_requests_sum_within_each_year(self):
        got = build.requests_by_year([
            {"date": "2025-12-31", "requests": "10", "bytes": "100", "tool": "9"},
            {"date": "2026-01-01", "requests": "1", "bytes": "5", "tool": "1"},
            {"date": "2026-01-02", "requests": "2", "bytes": "5", "tool": "0"},
        ], TODAY)
        self.assertEqual([(y["year"], y["requests"], y["days"], y["partial"]) for y in got],
                         [("2026", 3.0, 2, True), ("2025", 10.0, 1, False)])

    def test_window_is_the_last_n_days_up_to_today(self):
        rows = [{"date": d} for d in ("2026-11-18", "2026-11-19", "2026-12-16", "2026-12-17")]
        self.assertEqual([r["date"] for r in build.window(rows, 28, today=TODAY)],
                         ["2026-11-19", "2026-12-16"])


if __name__ == "__main__":
    unittest.main()
