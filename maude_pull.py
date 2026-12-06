#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
openFDA MAUDE device-family profiler
===================================

Build a device-family × year report-count matrix from the US FDA MAUDE database
(Manufacturer and User Facility Device Experience) without downloading millions
of individual reports.

Why this exists
---------------
For a 20-year, database-wide analysis of MAUDE we needed per-device-family report
counts. Two obvious routes fail in practice:

1. The openFDA aggregation endpoint (`count=<field>`) is unreliable for this
   endpoint: it may return HTTP 500 on large date windows.
2. `/device/event.json` caps `skip` at 25,000, so paging through ~20 million
   reports is impossible.

This script therefore enumerates *product codes* instead of reports. The FDA
product-classification table (~7,100 codes, 8 requests) gives one generic name
per code; codes are matched to clinically meaningful device families by keyword,
and each code's report total is then retrieved with a single `limit=1` query
whose `meta.results.total` is the exact count. Request cost drops from millions
to hundreds, and every count is exact rather than sampled.

Constraints you must respect
----------------------------
openFDA without an API key allows 1,000 requests/day and 240/minute. Enumerating
all 7,106 product codes will exhaust the daily quota (visible as HTTP 429).
Register a free key and export it as OPENFDA_KEY to raise the limit to
120,000/day, then use `--mode enumerate`.

Outputs
-------
1. `<out>.csv`          per product code: family, device class, total and per-year counts
2. `<out>_families.csv` per family: codes matched, codes queried, summed reports,
                        and whether that family was queried in full

Coverage semantics (important)
------------------------------
A family total is an *exact* count for the codes queried, but a *lower bound*
for the family as a whole unless every matched code was queried. The summary CSV
marks this explicitly with the `coverage` column (`complete` / `partial`), so a
family total is never silently compared against a fully covered one.

Usage
-----
    python maude_pull.py --smoke
    python maude_pull.py
    OPENFDA_KEY=xxxx python maude_pull.py --mode enumerate --max-requests 9000
    python maude_pull.py --codes FRN,LZG,MKJ --yearly-top 3
    python maude_pull.py --families-json my_families.json

Requires Python 3.8+ and no third-party packages.
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

EVENT_URL = "https://api.fda.gov/device/event.json"
CLASS_URL = "https://api.fda.gov/device/classification.json"
USER_AGENT = "maude-device-family-profiler/3.0"
DEFAULT_WINDOW = (2005, 2024)

# Keyword -> device family, matched against the generic device name in the FDA
# product-classification table. Override with --families-json for other settings.
DEFAULT_FAMILIES = {
    "infusion_pumps": ["infusion pump", "syringe pump", "infusion"],
    "ventilators": ["ventilator"],
    "patient_monitors": ["monitor, physiological", "physiological monitor", "monitor, cardiac"],
    "defibrillators": ["defibrillator"],
    "pacemakers_ep": ["pacemaker", "implantable pulse generator", "electrophysiology"],
    "electrosurgery": ["electrosurgical"],
    "surgical_robots": ["surgical, computer controlled", "robotically", "robotic"],
    "ct": ["computed tomography", "tomography, x-ray computed"],
    "mri": ["magnetic resonance", "nuclear magnetic resonance"],
    "ultrasound": ["ultrasound", "ultrasonic"],
    "xray_fluoro": ["x-ray", "radiographic", "fluoroscopic"],
    "anesthesia": ["anesthesia", "respirator"],
    "dialysis": ["hemodialysis", "dialyzer", "dialysis"],
    "endoscopy": ["endoscope", "laparoscope", "bronchoscope"],
    "laser": ["laser"],
    "bypass_iabp": ["cardiopulmonary bypass", "intra-aortic balloon", "balloon pump"],
}


class QuotaExhausted(SystemExit):
    """Raised when the request budget is spent; cache is preserved for resumption."""


class Budget:
    """Counts requests and enforces a hard cap so a run can be resumed tomorrow."""

    def __init__(self, cap):
        self.cap = cap
        self.used = 0

    def spend(self):
        if self.used >= self.cap:
            raise QuotaExhausted(
                "request budget exhausted (%d). Cache preserved; rerun later to resume." % self.cap
            )
        self.used += 1


def fetch(url, budget, retries=4, verbose=True):
    """Return decoded JSON, or None for 'no matching records' (HTTP 404)."""
    api_key = os.environ.get("OPENFDA_KEY", "").strip()
    if api_key:
        url += ("&" if "?" in url else "?") + "api_key=" + urllib.parse.quote(api_key)

    for attempt in range(retries):
        budget.spend()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code == 429:
                wait = int(exc.headers.get("Retry-After") or 0) or 5 * (attempt + 1)
                if verbose:
                    print("  [429] rate limited, sleeping %ds" % wait, file=sys.stderr)
                time.sleep(wait)
                continue
            if exc.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except Exception as exc:  # timeouts, DNS, TLS
            if verbose:
                print("  [retry] %s: %s" % (type(exc).__name__, url[:100]), file=sys.stderr)
            time.sleep(2 * (attempt + 1))

    if verbose:
        print("  [warn] giving up on %s" % url[:110], file=sys.stderr)
    return None


def search_expr(code=None, start=None, end=None):
    parts = []
    if start and end:
        parts.append("date_received:[%s TO %s]" % (start, end))
    if code:
        parts.append('device.device_report_product_code:"%s"' % code)
    return " AND ".join(parts)


def get_total(budget, code=None, start=None, end=None, verbose=True):
    params = {"search": search_expr(code, start, end), "limit": "1"}
    data = fetch(EVENT_URL + "?" + urllib.parse.urlencode(params), budget, verbose=verbose)
    if data is None:
        return 0
    try:
        return int(data["meta"]["results"]["total"])
    except (KeyError, TypeError, ValueError):
        return None


def load_classification(budget, cache_path, sleep, verbose=True):
    """Fetch (and cache) the FDA product-classification table: code -> generic name."""
    cache_file = os.path.splitext(cache_path)[0] + "_class.json"
    if os.path.exists(cache_file):
        with open(cache_file, encoding="utf-8") as fh:
            table = json.load(fh)
        if verbose:
            print("classification table loaded from cache: %d codes" % len(table))
        return table

    table, skip, page, total = {}, 0, 1000, None
    while True:
        url = CLASS_URL + "?" + urllib.parse.urlencode({"limit": str(page), "skip": str(skip)})
        data = fetch(url, budget, verbose=verbose)
        if data is None:
            break
        if total is None:
            total = int(data["meta"]["results"]["total"])
            if verbose:
                print("classification table: %d codes (~%d requests)" % (total, total // page + 1))
        for rec in data.get("results", []):
            code = rec.get("product_code")
            if not code:
                continue
            table[code] = {
                "name": (rec.get("device_name") or rec.get("generic_name") or "").strip(),
                "class": str(rec.get("device_class") or "").strip(),
                "specialty": (rec.get("medical_specialty_description") or "").strip(),
                "implant": str(rec.get("implant_flag") or "").strip(),
            }
        skip += page
        if skip >= (total or 0):
            break
        time.sleep(sleep)

    with open(cache_file, "w", encoding="utf-8") as fh:
        json.dump(table, fh, ensure_ascii=False)
    return table


def map_families(table, families):
    """Group product codes by family. A code joins the first family it matches."""
    buckets = {fam: [] for fam in families}
    claimed = set()
    for code in sorted(table):
        name = (table[code].get("name") or "").lower()
        for fam, keys in families.items():
            if code in claimed:
                break
            if any(k in name for k in keys):
                buckets[fam].append(code)
                claimed.add(code)
    return buckets


def select_codes(buckets, per_family, max_codes, fam_order):
    """Pick codes with a per-family quota, then interleave families when truncating.

    Truncating a flat list favours whichever family is enumerated first, which
    silently destroys cross-family comparability. Round-robin keeps selection
    balanced even when max_codes is the binding constraint.
    """
    queues = {fam: list(buckets[fam][:per_family]) for fam in fam_order}
    picked = []
    while any(queues.values()):
        for fam in fam_order:
            if queues[fam]:
                picked.append((queues[fam].pop(0), fam))
            if len(picked) >= max_codes:
                return picked
    return picked


class Cache:
    """Append-only JSONL cache: key = '<code>|ALL' or '<code>|<year>'."""

    def __init__(self, path):
        self.path = path
        self.data = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        self.data[rec["key"]] = rec["n"]
                    except (json.JSONDecodeError, KeyError):
                        continue

    def get(self, key):
        return self.data.get(key)

    def put(self, key, n):
        self.data[key] = n
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": key, "n": n}) + "\n")


def load_families(path):
    if not path:
        return DEFAULT_FAMILIES
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise SystemExit("--families-json must be an object of {family: [keyword, ...]}")
    families = {k: v for k, v in raw.items() if not k.startswith("_")}
    if not families or not all(isinstance(v, list) for v in families.values()):
        raise SystemExit("--families-json must be an object of {family: [keyword, ...]}")
    return {k: [str(x).lower() for x in v] for k, v in families.items()}


def main():
    ap = argparse.ArgumentParser(
        description="Profile MAUDE report counts by FDA product code and device family."
    )
    ap.add_argument("--mode", choices=["families", "codes", "enumerate"], default="families")
    ap.add_argument("--codes", default="", help="comma-separated product codes (--mode codes)")
    ap.add_argument("--years", default="%d-%d" % DEFAULT_WINDOW)
    ap.add_argument("--yearly-top", "--top-years", dest="yearly_top", type=int, default=12,
                    help="how many top codes also get a per-year series")
    ap.add_argument("--max-codes", type=int, default=160)
    ap.add_argument("--per-family", type=int, default=10)
    ap.add_argument("--max-requests", type=int, default=950)
    ap.add_argument("--sleep", type=float, default=0.28)
    ap.add_argument("--families-json", default="", help="override the built-in family keywords")
    ap.add_argument("--cache", default="maude_cache.jsonl")
    ap.add_argument("--out", default="maude_product_codes.csv")
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()

    if os.environ.get("OPENFDA_KEY", "").strip():
        args.max_requests = max(args.max_requests, 20000)
        args.sleep = min(args.sleep, 0.26)
        print("API key detected: daily limit raised, --max-requests %d" % args.max_requests)
    else:
        print("No OPENFDA_KEY: staying within the 1,000/day anonymous limit "
              "(--max-requests %d)" % args.max_requests)

    budget = Budget(args.max_requests)
    try:
        y0, y1 = [int(x) for x in args.years.split("-")]
    except ValueError:
        raise SystemExit("--years must look like 2005-2024")
    if y1 < y0:
        raise SystemExit("--years end year precedes start year")
    years = list(range(y0, y1 + 1))
    window = ("%d0101" % y0, "%d1231" % y1)
    families = load_families(args.families_json)
    print("window %d-%d | delay %.2fs/request | families %d" % (y0, y1, args.sleep, len(families)))

    if args.mode == "codes":
        pairs = [(c.strip().upper(), "custom") for c in args.codes.split(",") if c.strip()]
        buckets = {}
    else:
        table = load_classification(budget, args.cache, args.sleep)
        if not table:
            print("could not load the classification table; check network access", file=sys.stderr)
            return 1
        buckets = map_families(table, families)
        if args.mode == "enumerate":
            pairs = [(c, "enumerate") for c in sorted(table)]
            if not os.environ.get("OPENFDA_KEY", "").strip():
                print("note: --mode enumerate without a key will stop at the daily quota",
                      file=sys.stderr)
        else:
            pairs = select_codes(buckets, args.per_family, args.max_codes, list(families))

    if args.smoke:
        pairs = pairs[:5]
        args.yearly_top = 2
        print("[smoke] %d codes, %d yearly series" % (len(pairs), args.yearly_top))

    cache = Cache(args.cache)

    print("\n[stage 1] total %d-%d per code (%d codes)" % (y0, y1, len(pairs)))
    totals, fam_sum = {}, defaultdict(int)
    for i, (code, fam) in enumerate(pairs, 1):
        key = code + "|ALL"
        n = cache.get(key)
        if n is None:
            n = get_total(budget, code, window[0], window[1])
            if n is None:
                continue
            cache.put(key, n)
            time.sleep(args.sleep)
        totals[code] = n
        fam_sum[fam] += n
        if i % 20 == 0 or args.smoke:
            print("  %d/%d (%d requests)" % (i, len(pairs), budget.used))

    ranked = sorted(totals.items(), key=lambda kv: -kv[1])
    top = [c for c, n in ranked[: args.yearly_top] if n > 0]

    print("\n[stage 2] per-year series for the top %d codes" % len(top))
    matrix = {}
    for code in top:
        row = {}
        for yr in years:
            key = "%s|%d" % (code, yr)
            n = cache.get(key)
            if n is None:
                n = get_total(budget, code, "%d0101" % yr, "%d1231" % yr) or 0
                cache.put(key, n)
                time.sleep(args.sleep)
            row[yr] = n
        matrix[code] = row
        print("  %s done" % code)

    fam_of = {code: fam for code, fam in pairs}

    with open(args.out, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["product_code", "family", "device_name", "device_class", "medical_specialty",
                    "total_%d_%d" % (y0, y1)] + ["n_%d" % y for y in years])
        for code in top:
            info = (table.get(code, {}) if args.mode != "codes" else {})
            w.writerow([code, fam_of.get(code, ""), info.get("name", ""), info.get("class", ""),
                        info.get("specialty", ""), totals[code]] + [matrix[code][y] for y in years])

    fam_out = os.path.splitext(args.out)[0] + "_families.csv"
    with open(fam_out, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["family", "codes_matched", "codes_queried", "reports_queried_total",
                    "coverage", "note"])
        for fam in families:
            matched = len(buckets.get(fam, []))
            queried = sum(1 for c, f in pairs if f == fam)
            if not matched:
                continue
            coverage = "complete" if queried >= matched else "partial"
            note = "" if coverage == "complete" else "lower_bound"
            w.writerow([fam, matched, queried, fam_sum.get(fam, 0), coverage, note])

    print("\nwrote %s" % os.path.abspath(args.out))
    print("wrote %s" % os.path.abspath(fam_out))
    print("requests used: %d of %d" % (budget.used, budget.cap))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except QuotaExhausted as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
