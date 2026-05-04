#!/usr/bin/env python3
"""
Build a CSV of S&P 500 + Nasdaq 100 companies showing, per share class:
  - shares outstanding (current / latest reported)
  - shares issued       (latest reported)
  - shares authorized   (per articles of incorporation, latest reported)

Source of truth: SEC EDGAR XBRL company-facts API (data.sec.gov).
Authorized shares come from the equity footnote of each company's latest 10-K
(XBRL tag us-gaap:CommonStockSharesAuthorized), broken out by share class via
the dei:LegalEntityAxis / us-gaap:StatementClassOfStockAxis dimension members
(CommonClassAMember, CommonClassBMember, etc.) for multi-class issuers.

USAGE:
    pip install requests
    # SEC's fair-access policy requires identifying yourself in the User-Agent.
    # https://www.sec.gov/os/accessing-edgar-data
    export EDGAR_USER_AGENT="Your Name your.email@example.com"
    python build_share_data.py \
        --sp500   data/sp500_constituents.csv \
        --nasdaq100 data/nasdaq100_top.csv \
        --out     out/share_data.csv

Notes on multi-class companies:
  Alphabet (GOOGL/GOOG), Meta (META), Berkshire (BRK.A/BRK.B), Ford (F),
  Fox (FOXA/FOX), News Corp (NWSA/NWS), Lennar (LEN/LEN.B), Nasdaq 100 GOOGL+GOOG,
  etc. file ONE 10-K per CIK but report authorized + issued + outstanding for
  EACH class separately. The script keys on (CIK, class) and emits one row per
  class. Do not double-count by ticker.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import requests

EDGAR_BASE = "https://data.sec.gov"
TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
SLEEP_SECONDS = 0.12  # SEC fair-access: <=10 req/sec

AUTHORIZED_TAGS = ("CommonStockSharesAuthorized",)
ISSUED_TAGS = ("CommonStockSharesIssued",)
OUTSTANDING_TAGS = ("CommonStockSharesOutstanding",)
COVER_OUTSTANDING_TAGS = ("EntityCommonStockSharesOutstanding",)  # dei

CLASS_AXES = (
    "us-gaap:StatementClassOfStockAxis",
    "us-gaap:ClassOfStockDomain",
    "srt:CommonClassOfStockAxis",
    "us-gaap:CommonStockMember",
)


@dataclass
class ClassRow:
    cik: str
    company: str
    indices: set[str] = field(default_factory=set)
    tickers: set[str] = field(default_factory=set)
    share_class: str = "Common"
    authorized: int | None = None
    authorized_as_of: str | None = None
    issued: int | None = None
    issued_as_of: str | None = None
    outstanding: int | None = None
    outstanding_as_of: str | None = None


def make_session(user_agent: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": user_agent,
        "Accept-Encoding": "gzip, deflate",
        "Host": "data.sec.gov",
    })
    return s


def load_ticker_map(session: requests.Session) -> dict[str, str]:
    """Return {ticker_uppercase: zero-padded CIK10}."""
    headers = dict(session.headers)
    headers["Host"] = "www.sec.gov"
    r = requests.get(TICKER_MAP_URL, headers=headers, timeout=30)
    r.raise_for_status()
    data = r.json()
    out: dict[str, str] = {}
    for entry in data.values():
        out[entry["ticker"].upper()] = str(entry["cik_str"]).zfill(10)
    return out


def read_constituents(path: Path, ticker_col: str, name_col: str | None,
                      cik_col: str | None) -> list[dict]:
    rows: list[dict] = []
    with path.open(newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            ticker = r.get(ticker_col, "").strip().upper()
            if not ticker:
                continue
            rows.append({
                "ticker": ticker,
                "name": (r.get(name_col, "") if name_col else "").strip(),
                "cik": (r.get(cik_col, "") if cik_col else "").strip(),
            })
    return rows


def normalize_cik(raw: str) -> str | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    return digits.zfill(10)


def fetch_company_facts(session: requests.Session, cik10: str) -> dict | None:
    url = f"{EDGAR_BASE}/api/xbrl/companyfacts/CIK{cik10}.json"
    for attempt in range(4):
        r = session.get(url, timeout=30)
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        if r.status_code in (429, 503):
            time.sleep(2 ** attempt)
            continue
        r.raise_for_status()
    return None


def latest_facts_by_class(facts: dict, tag_names: Iterable[str]) -> dict[str, tuple[int, str]]:
    """For each share-class member, return (value, end_date) from the most recent fact.

    Most companies file a single non-dimensional fact for the whole class -> "Common".
    Multi-class issuers file one fact per class with a `frame`-less dimension member.
    """
    out: dict[str, tuple[int, str]] = {}
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    dei = facts.get("facts", {}).get("dei", {})

    for tag in tag_names:
        for ns in (us_gaap, dei):
            if tag not in ns:
                continue
            units = ns[tag].get("units", {})
            for unit_label, entries in units.items():
                if "shares" not in unit_label.lower():
                    continue
                for e in entries:
                    cls = _class_from_fact(e)
                    end = e.get("end") or ""
                    val = e.get("val")
                    if val is None:
                        continue
                    prev = out.get(cls)
                    if prev is None or end > prev[1]:
                        out[cls] = (int(val), end)
    return out


def _class_from_fact(e: dict) -> str:
    """Extract a share-class label from a single XBRL fact entry."""
    # Some company-facts entries include 'segment' or 'dimensions'; many do not
    # for non-dimensional facts. The companyfacts API mostly strips dimensions,
    # so we may only get the default ("Common"). For full multi-class precision,
    # parse the source 10-K facts directly via the /api/xbrl/frames or /companyconcept
    # endpoints.
    for key in ("segment", "dimensions", "axis"):
        v = e.get(key)
        if not v:
            continue
        s = json.dumps(v) if not isinstance(v, str) else v
        s_low = s.lower()
        for marker, label in (
            ("commonclassamember", "Class A"),
            ("commonclassbmember", "Class B"),
            ("commonclasscmember", "Class C"),
            ("classaa", "Class A"),
            ("classbb", "Class B"),
        ):
            if marker in s_low:
                return label
    return "Common"


def fetch_concept_by_class(session: requests.Session, cik10: str,
                           concept: str) -> dict[str, tuple[int, str]]:
    """Fall back to /companyconcept which DOES preserve dimensions, so we can
    reliably split by share class for multi-class issuers."""
    url = f"{EDGAR_BASE}/api/xbrl/companyconcept/CIK{cik10}/us-gaap/{concept}.json"
    r = session.get(url, timeout=30)
    if r.status_code != 200:
        return {}
    data = r.json()
    out: dict[str, tuple[int, str]] = {}
    for unit_label, entries in data.get("units", {}).items():
        if "shares" not in unit_label.lower():
            continue
        for e in entries:
            cls = _class_from_fact(e)
            end = e.get("end") or ""
            val = e.get("val")
            if val is None:
                continue
            prev = out.get(cls)
            if prev is None or end > prev[1]:
                out[cls] = (int(val), end)
    return out


def collect(session: requests.Session, cik10: str) -> dict[str, ClassRow]:
    facts = fetch_company_facts(session, cik10)
    if facts is None:
        return {}
    company = facts.get("entityName", "")

    auth = fetch_concept_by_class(session, cik10, "CommonStockSharesAuthorized") \
        or latest_facts_by_class(facts, AUTHORIZED_TAGS)
    iss  = fetch_concept_by_class(session, cik10, "CommonStockSharesIssued") \
        or latest_facts_by_class(facts, ISSUED_TAGS)
    out_ = fetch_concept_by_class(session, cik10, "CommonStockSharesOutstanding") \
        or latest_facts_by_class(facts, OUTSTANDING_TAGS)

    classes = set(auth) | set(iss) | set(out_)
    if not classes:
        classes = {"Common"}

    rows: dict[str, ClassRow] = {}
    for cls in classes:
        row = ClassRow(cik=cik10, company=company, share_class=cls)
        if cls in auth:
            row.authorized, row.authorized_as_of = auth[cls]
        if cls in iss:
            row.issued, row.issued_as_of = iss[cls]
        if cls in out_:
            row.outstanding, row.outstanding_as_of = out_[cls]
        rows[cls] = row
    return rows


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--sp500", type=Path, required=True)
    p.add_argument("--nasdaq100", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--limit", type=int, default=0,
                   help="If >0, only process this many unique CIKs (smoke test).")
    args = p.parse_args()

    ua = os.environ.get("EDGAR_USER_AGENT", "").strip()
    if not ua or "@" not in ua:
        sys.stderr.write(
            "ERROR: set EDGAR_USER_AGENT='Your Name your.email@example.com'\n"
            "SEC requires a contact email in the User-Agent for fair-access.\n")
        return 2

    session = make_session(ua)

    sp500 = read_constituents(args.sp500, "Symbol", "Security", "CIK")
    n100  = read_constituents(args.nasdaq100, "symbol", "name", None)

    by_ticker: dict[str, dict] = {}
    indices: dict[str, set[str]] = defaultdict(set)
    for r in sp500:
        by_ticker.setdefault(r["ticker"], r)
        indices[r["ticker"]].add("SP500")
    for r in n100:
        by_ticker.setdefault(r["ticker"], r)
        indices[r["ticker"]].add("NASDAQ100")

    sys.stderr.write(f"Loaded {len(sp500)} S&P 500 + {len(n100)} Nasdaq sources -> "
                     f"{len(by_ticker)} unique tickers\n")

    sys.stderr.write("Fetching SEC ticker -> CIK map...\n")
    ticker_to_cik = load_ticker_map(session)

    cik_to_tickers: dict[str, set[str]] = defaultdict(set)
    cik_to_idx: dict[str, set[str]] = defaultdict(set)
    cik_to_name: dict[str, str] = {}
    missing: list[str] = []
    for ticker, r in by_ticker.items():
        cik = normalize_cik(r["cik"]) or ticker_to_cik.get(ticker)
        if not cik:
            # Handle Yahoo-style class tickers (BRK-B, BF-B) -> SEC uses no separator
            for sep in ("-", "."):
                if sep in ticker:
                    alt = ticker.replace(sep, "")
                    cik = ticker_to_cik.get(alt)
                    if cik:
                        break
        if not cik:
            missing.append(ticker)
            continue
        cik_to_tickers[cik].add(ticker)
        cik_to_idx[cik] |= indices[ticker]
        cik_to_name.setdefault(cik, r["name"])

    if missing:
        sys.stderr.write(f"WARN: no CIK for {len(missing)} tickers: "
                         f"{', '.join(sorted(missing)[:20])}{'...' if len(missing)>20 else ''}\n")

    ciks = sorted(cik_to_tickers)
    if args.limit:
        ciks = ciks[:args.limit]

    args.out.parent.mkdir(parents=True, exist_ok=True)
    fields_out = [
        "indices", "tickers", "cik", "company", "share_class",
        "authorized", "authorized_as_of",
        "issued", "issued_as_of",
        "outstanding", "outstanding_as_of",
        "headroom_authorized_minus_issued",
    ]
    with args.out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields_out)
        w.writeheader()
        for i, cik in enumerate(ciks, 1):
            try:
                rows = collect(session, cik)
            except requests.HTTPError as e:
                sys.stderr.write(f"  {cik}: HTTP error {e}\n")
                rows = {}
            time.sleep(SLEEP_SECONDS)

            tickers_str = ",".join(sorted(cik_to_tickers[cik]))
            indices_str = ",".join(sorted(cik_to_idx[cik]))
            company_disp = cik_to_name.get(cik) or ""
            if not rows:
                w.writerow({
                    "indices": indices_str, "tickers": tickers_str,
                    "cik": cik, "company": company_disp, "share_class": "",
                    "authorized": "", "authorized_as_of": "",
                    "issued": "", "issued_as_of": "",
                    "outstanding": "", "outstanding_as_of": "",
                    "headroom_authorized_minus_issued": "",
                })
            else:
                for cls, row in sorted(rows.items()):
                    headroom = ""
                    if row.authorized is not None and row.issued is not None:
                        headroom = row.authorized - row.issued
                    w.writerow({
                        "indices": indices_str, "tickers": tickers_str,
                        "cik": cik,
                        "company": row.company or company_disp,
                        "share_class": cls,
                        "authorized": row.authorized if row.authorized is not None else "",
                        "authorized_as_of": row.authorized_as_of or "",
                        "issued": row.issued if row.issued is not None else "",
                        "issued_as_of": row.issued_as_of or "",
                        "outstanding": row.outstanding if row.outstanding is not None else "",
                        "outstanding_as_of": row.outstanding_as_of or "",
                        "headroom_authorized_minus_issued": headroom,
                    })

            if i % 25 == 0 or i == len(ciks):
                sys.stderr.write(f"  [{i}/{len(ciks)}] {cik} {company_disp}\n")

    sys.stderr.write(f"Wrote {args.out}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
