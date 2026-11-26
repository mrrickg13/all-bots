"""Congressional STOCK Act trades from the Disclosed Capitol API.

Trades are synced incrementally into the local SQLite db (table congress_trades), so a
night costs ~2 small calls instead of re-downloading 30 days. Credit math on the Core plan
(7,500/month): 15 credits per call + 1 per row. A 30-day backfill is roughly 700–1,000 credits
once; nightly syncs are typically under 150 credits.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import date, timedelta

import pandas as pd
import requests

log = logging.getLogger(__name__)

BASE = "https://api.disclosedcapitol.com"
PAGE = 1000
BACKFILL_DAYS = int(os.environ.get("CONGRESS_BACKFILL_DAYS", 30))  # factor window is 30
OVERLAP_DAYS = 5          # re-pull a few days back: late-parsed filings show up with older dates

SCHEMA = """
CREATE TABLE IF NOT EXISTS congress_trades (
  id INTEGER PRIMARY KEY, politician_id INTEGER, politician_name TEXT, party TEXT,
  chamber TEXT, ticker TEXT, trade_type TEXT, owner TEXT, amount_low REAL, amount_high REAL,
  transaction_date TEXT, disclosure_date TEXT);
CREATE INDEX IF NOT EXISTS ix_congress_disc ON congress_trades (disclosure_date);
"""


def api_key() -> str | None:
    return os.environ.get("DISCLOSED_CAPITOL_API_KEY") or None


def parse_amount(s) -> tuple[float, float]:
    """'$1,001 - $15,000' -> (1001, 15000); 'Over $50,000,000' -> (5e7, 5e7)."""
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", str(s or ""))]
    if not nums:
        return float("nan"), float("nan")
    return (nums[0], nums[1]) if len(nums) > 1 else (nums[0], nums[0])


def _get(session: requests.Session, params: dict) -> list[dict]:
    for attempt in range(4):
        r = session.get(f"{BASE}/trades", params=params, timeout=60)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 10)) + 1)
            continue
        if r.status_code == 402:
            raise RuntimeError(f"out of Disclosed Capitol credits: {r.text[:200]}")
        r.raise_for_status()
        if "x-credits-remaining" in r.headers:
            log.info("congress: charged %s credits, %s remaining",
                     r.headers.get("x-credits-charged"), r.headers["x-credits-remaining"])
        return r.json()
    raise RuntimeError("rate-limited by Disclosed Capitol after retries")


def fetch(date_from: str, date_to: str, key: str) -> pd.DataFrame:
    s = requests.Session()
    s.headers.update({"DC-API-Key": key, "User-Agent": "swingrank/0.1"})
    rows: list[dict] = []
    for chamber in ("House", "Senate"):          # keeps executive-branch rows (5 credits each) out
        offset = 0
        while True:
            page = _get(s, {"date_from": date_from, "date_to": date_to, "chamber": chamber,
                            "asset_type": "Stock", "limit": PAGE, "offset": offset,
                            "sort_by": "disclosure_date", "sort_dir": "desc"})
            rows.extend(page)
            if len(page) < PAGE:
                break
            offset += PAGE
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    lo_hi = df.get("amount_range", pd.Series(index=df.index, dtype=object)).map(parse_amount)
    df["amount_low"] = [a for a, _ in lo_hi]
    df["amount_high"] = [b for _, b in lo_hi]
    cols = ["id", "politician_id", "politician_name", "party", "chamber", "ticker", "trade_type",
            "owner", "amount_low", "amount_high", "transaction_date", "disclosure_date"]
    return df.reindex(columns=cols)


def sync(con, key: str, today: date | None = None) -> int:
    """Pull new disclosures into congress_trades. Returns rows upserted."""
    con.executescript(SCHEMA)
    today = today or date.today()
    last = con.execute("SELECT MAX(disclosure_date) FROM congress_trades").fetchone()[0]
    start = (date.fromisoformat(last) - timedelta(days=OVERLAP_DAYS)) if last \
        else today - timedelta(days=BACKFILL_DAYS)
    df = fetch(start.isoformat(), today.isoformat(), key)
    if df.empty:
        return 0
    df = df.dropna(subset=["id"])
    with con:
        con.executemany(
            "INSERT OR REPLACE INTO congress_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [tuple(None if pd.isna(v) else v for v in r) for r in df.itertuples(index=False)])
    log.info("congress: synced %d trades (%s to %s)", len(df), start, today)
    return len(df)


def load(con, asof: str, window_days: int = 30) -> pd.DataFrame:
    """Trades *disclosed* in the window ending at asof (what the public could know then)."""
    con.executescript(SCHEMA)
    start = (pd.Timestamp(asof) - pd.Timedelta(days=window_days)).strftime("%Y-%m-%d")
    return pd.read_sql("SELECT * FROM congress_trades WHERE disclosure_date > ? AND disclosure_date <= ?",
                       con, params=(start, asof))


def has_recent_sync(con, asof: str, max_gap_days: int = 7) -> bool:
    con.executescript(SCHEMA)
    last = con.execute("SELECT MAX(disclosure_date) FROM congress_trades").fetchone()[0]
    return bool(last) and (pd.Timestamp(asof) - pd.Timestamp(last)).days <= max_gap_days
