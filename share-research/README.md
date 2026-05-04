# Share research: S&P 500 + Nasdaq 100 — authorized vs. issued vs. outstanding

This builds a CSV of every S&P 500 and Nasdaq 100 company showing, **per share
class**:

| column | meaning | source |
|---|---|---|
| `authorized` | shares authorized in the articles of incorporation | 10-K equity footnote, XBRL `us-gaap:CommonStockSharesAuthorized` |
| `issued` | shares actually issued | 10-K, `us-gaap:CommonStockSharesIssued` |
| `outstanding` | shares outstanding (issued − treasury) | 10-K cover / `us-gaap:CommonStockSharesOutstanding` and `dei:EntityCommonStockSharesOutstanding` |
| `headroom_authorized_minus_issued` | how many new shares the company can issue without amending its charter | derived |

Multi-class companies (Alphabet GOOGL/GOOG, Meta, Berkshire, Ford, News Corp,
Fox, Lennar, etc.) emit one row **per share class**, keyed on CIK + class. The
`tickers` column lists every constituent ticker that maps to that CIK so you
don't double-count.

## Why this can't be run from inside the Claude Code sandbox

The Anthropic egress proxy (`sandbox-egress-production`) only allowlists a few
hosts (`raw.githubusercontent.com`, `pypi.org`, …). `data.sec.gov` and
`www.sec.gov` are blocked, returning HTTP 403 with body `Host not in
allowlist`. EDGAR is the only canonical source for **authorized** shares — no
commercial market-data feed publishes it (they only carry outstanding).

## Run it locally

```sh
pip install requests
export EDGAR_USER_AGENT="Your Name your.email@example.com"   # SEC fair-access
python build_share_data.py \
    --sp500   data/sp500_constituents.csv \
    --nasdaq100 data/nasdaq100_top.csv \
    --out     out/share_data.csv
```

Smoke test on the first 10 issuers:

```sh
python build_share_data.py --sp500 data/sp500_constituents.csv \
    --nasdaq100 data/nasdaq100_top.csv --out out/sample.csv --limit 10
```

Expect ~550 unique CIKs (S&P 500 ∪ Nasdaq 100 has heavy overlap), ~3 minutes
end to end at the throttle (10 req/sec ceiling per SEC).

## Inputs in `data/`

- `sp500_constituents.csv` — from
  [`datasets/s-and-p-500-companies`](https://github.com/datasets/s-and-p-500-companies)
  (503 rows; includes CIKs).
- `nasdaq100_top.csv` — from
  [`Ate329/top-us-stock-tickers`](https://github.com/Ate329/top-us-stock-tickers).
  Note: this is "top 100 US tickers by market cap", which has ~95% overlap
  with the actual Nasdaq-100 index but is not identical. Swap in a true
  index-constituents file if you have one (e.g.
  `https://yfiua.github.io/index-constituents/constituents-nasdaq100.csv`).
- `ndx_old.csv` — historical Nasdaq-100 ticker list, kept for reference.

## How class splitting works

EDGAR's `companyfacts` endpoint flattens dimensions, so a multi-class issuer
may show up there as a single "Common" row. The script falls back to
`companyconcept/CIK{n}/us-gaap/{tag}.json`, which **does** preserve
`segment`/`dimensions` blocks. Class members detected:

- `us-gaap:CommonClassAMember` → `Class A`
- `us-gaap:CommonClassBMember` → `Class B`
- `us-gaap:CommonClassCMember` → `Class C`

If a class still doesn't split cleanly (some issuers use bespoke domain
members, e.g. Comcast's `ClassACommonStock` vs `ClassBCommonStock`), inspect
the raw JSON and extend the marker list in `_class_from_fact`.

## Caveats

- "Authorized" reported in XBRL is from the most recent 10-K snapshot. If a
  charter amendment hasn't yet been reported in a 10-K, EDGAR will lag.
- Some companies report authorized only in textual narrative, not XBRL. For
  those, `authorized` will be blank and you need to read Exhibit 3.1 of the
  charter manually.
- Preferred stock authorizations are NOT included (different tag,
  `us-gaap:PreferredStockSharesAuthorized`). Add it if you need full picture.
