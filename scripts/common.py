"""Paths, registry loading and CSV upsert — shared by the fetch and build steps.

Everything the pipeline writes is a plain CSV under static/data/, committed to
the repo. That is deliberate:

  * GA4's default data retention is 2 months, so a site that re-queried its
    whole history every run would silently lose its past. Accumulating locally
    makes the archive independent of the property's retention setting.
  * the CSVs are served as-is at calcofi.io/analytics/data/..., so anyone can
    check the numbers or re-plot them without the API.
"""

from __future__ import annotations

import csv
import datetime as dt
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "static" / "data"          # published + accumulated CSVs
USAGE = ROOT / "data" / "usage"          # per-product JSON consumed by Hugo
CONTENT = ROOT / "content" / "products"  # generated page stubs
REGISTRY = ROOT / "data" / "registry.yml"


def load_registry() -> dict:
    with open(REGISTRY) as f:
        return yaml.safe_load(f)


def products(reg: dict | None = None) -> list[dict]:
    return (reg or load_registry())["products"]


def iso_date(v) -> str:
    """GA4 returns `date` as YYYYMMDD; everything downstream compares ISO strings.

    "20260728" sorts ABOVE every ISO date ("0" > "-"), so leaving it raw
    silently empties every window and reports 0 users from a full pull.
    """
    v = str(v or "")
    if len(v) == 8 and v.isdigit():
        return f"{v[:4]}-{v[4:6]}-{v[6:]}"
    return v


def _key(r: dict, key: list[str]) -> tuple:
    return tuple(iso_date(r.get(k, "")) if k == "date" else str(r.get(k, "")) for k in key)


def write_csv(path: pathlib.Path, rows: list[dict], fieldnames: list[str]) -> int:
    """REPLACE the CSV at `path` with `rows`.

    For rolling snapshots (the 365-day geography, the 90-day events, the
    trailing-window totals): the file is what GA4 says now, so a country or an
    event that has dropped out of the window must drop out of the file too.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def upsert_csv(path: pathlib.Path, rows: list[dict], key: list[str],
               fieldnames: list[str]) -> int:
    """Merge `rows` into the CSV at `path`, replacing rows with a matching key.

    GA4 revises recent days for ~48h as late hits land, so each run re-fetches a
    trailing window and overwrites those dates rather than appending duplicates.
    Returns the total row count written.

    A `date` key is normalized to ISO on the way in AND when the existing file
    is read. The first pull ever made wrote raw YYYYMMDD dates; those rows sorted
    after every ISO row, so they were plotted last and never fell in a window.
    Where a file holds both spellings of one day the ISO row wins: it is the
    later pull.
    """
    existing: dict[tuple, dict] = {}
    for r in read_csv(path):
        if "date" in r:
            was_iso = r["date"] == iso_date(r["date"])
            r["date"] = iso_date(r["date"])
            if not was_iso and _key(r, key) in existing:
                continue
        existing[_key(r, key)] = r

    for r in rows:
        if "date" in r:
            r = {**r, "date": iso_date(r["date"])}
        existing[_key(r, key)] = r

    merged = [existing[k] for k in sorted(existing)]
    return write_csv(path, merged, fieldnames)


# ── the yearly archive ───────────────────────────────────────────────────────

# how long after New Year a just-ended year may still be revised: GA4 keeps
# adjusting the last days of December for a while, and this is generous
YEAR_GRACE_DAYS = 15


def year_is_closed(year: int, today: dt.date) -> bool:
    """True once `year` is over and its last days have settled in GA4."""
    return today > dt.date(year + 1, 1, YEAR_GRACE_DAYS)


def merge_annual(path: pathlib.Path, rows: list[dict], key: list[str],
                 fieldnames: list[str], today: dt.date | None = None,
                 force: bool = False) -> int:
    """Merge yearly rows into the archive at `path` WITHOUT rewriting the past.

    This file is the copy that must outlive Google's: once a year is closed its
    row is written once and then left alone. A plain upsert would not do that —
    if GA4 one day returns a year it has partly expired, the smaller number
    would silently replace the complete one.

    So a row is written when its year is still open (the current year, and the
    one before it for the first `YEAR_GRACE_DAYS` of January), or when the
    archive has no row for it yet. `force` (the `--backfill` flag) overwrites
    closed years too — for when a registry change means the past was attributed
    wrongly and should be re-read from whatever GA4 still holds.

    `key` must include "year". Every written row is stamped with `pulled`, the
    day it was last read from GA4.
    """
    today = today or dt.date.today()
    existing = {_key(r, key): r for r in read_csv(path)}
    for r in rows:
        y = str(r.get("year", ""))
        if not (len(y) == 4 and y.isdigit()):
            continue          # "(other)" and the like are not a year
        k = _key(r, key)
        if k in existing and year_is_closed(int(y), today) and not force:
            continue
        existing[k] = {**r, "pulled": today.isoformat()}
    merged = [existing[k] for k in sorted(existing)]
    return write_csv(path, merged, fieldnames)


def read_csv(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))
