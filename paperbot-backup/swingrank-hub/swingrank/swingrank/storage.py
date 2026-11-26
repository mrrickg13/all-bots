"""SQLite storage. Every run saves raw factor values point-in-time so weights can be
re-scored at any time and, in v2, graded against forward returns."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  asof TEXT PRIMARY KEY, started TEXT, finished TEXT, n_tickers INTEGER, demo INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS meta (
  asof TEXT, ticker TEXT, name TEXT, sector TEXT, price REAL, adv20 REAL, market_cap REAL,
  PRIMARY KEY (asof, ticker));
CREATE TABLE IF NOT EXISTS snapshots (
  asof TEXT, ticker TEXT, factor TEXT, value REAL, PRIMARY KEY (asof, ticker, factor));
CREATE TABLE IF NOT EXISTS prices (
  date TEXT, ticker TEXT, close REAL, PRIMARY KEY (date, ticker));
CREATE TABLE IF NOT EXISTS bars (
  date TEXT, ticker TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
  PRIMARY KEY (date, ticker));
"""

META_COLS = ["name", "sector", "price", "adv20", "market_cap"]


def connect(path: Path) -> sqlite3.Connection:
    """Open the database. Waits up to 60s for a lock instead of failing, and uses WAL mode so the
    dashboard can read while the nightly job writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA busy_timeout=60000")
    try:
        con.execute("PRAGMA journal_mode=WAL")   # persistent once set; fails harmlessly while another writer is busy
    except sqlite3.OperationalError:
        pass
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"runs", "meta", "snapshots", "prices", "bars"} <= have:  # only write the schema when something is missing
        con.executescript(SCHEMA)
    return con


def save_run(con, asof: str, factors: pd.DataFrame, meta: pd.DataFrame,
             started: str, demo: bool, notes: str = "") -> None:
    with con:
        con.execute("DELETE FROM snapshots WHERE asof=?", (asof,))
        con.execute("DELETE FROM meta WHERE asof=?", (asof,))
        long = factors.rename_axis("ticker").reset_index().melt(
            id_vars="ticker", var_name="factor", value_name="value").dropna(subset=["value"])
        con.executemany("INSERT INTO snapshots VALUES (?,?,?,?)",
                        [(asof, t, f, float(v)) for t, f, v in long.itertuples(index=False)])
        m = meta.reindex(columns=META_COLS)
        con.executemany("INSERT INTO meta VALUES (?,?,?,?,?,?,?)", [
            (asof, t, *[None if (isinstance(v, float) and np.isnan(v)) else v for v in row])
            for t, row in zip(m.index, m.itertuples(index=False))])
        con.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?)", (
            asof, started, datetime.now(timezone.utc).isoformat(timespec="seconds"),
            len(meta), int(demo), notes))


def save_prices(con, close: pd.DataFrame) -> None:
    long = close.copy().rename_axis("date").reset_index().melt(
        id_vars="date", var_name="ticker", value_name="close").dropna()
    long["date"] = pd.to_datetime(long["date"]).dt.strftime("%Y-%m-%d")
    with con:
        con.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?)",
                        list(long.itertuples(index=False, name=None)))


def run_dates(con) -> list[str]:
    return [r[0] for r in con.execute("SELECT asof FROM runs ORDER BY asof DESC")]


def run_info(con, asof: str) -> dict:
    r = con.execute("SELECT asof, started, finished, n_tickers, demo, notes FROM runs WHERE asof=?",
                    (asof,)).fetchone()
    return dict(zip(["asof", "started", "finished", "n_tickers", "demo", "notes"], r)) if r else {}


def load_recent(con, asof: str, max_age_days: int, factors: list[str]):
    """Most recent stored value per (ticker, factor) within max_age_days up to asof,
    plus the most recent name/sector per ticker. Used to fill fetch gaps."""
    start = (pd.Timestamp(asof) - pd.Timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    q = ",".join("?" * len(factors))
    vals = pd.read_sql(
        f"SELECT asof, ticker, factor, value FROM snapshots WHERE asof BETWEEN ? AND ? AND factor IN ({q})",
        con, params=(start, asof, *factors))
    vals = (vals.sort_values("asof").groupby(["ticker", "factor"]).value.last().unstack()
            if len(vals) else pd.DataFrame())
    meta = pd.read_sql("SELECT asof, ticker, name, sector FROM meta WHERE asof BETWEEN ? AND ? "
                       "AND sector IS NOT NULL", con, params=(start, asof))
    meta = meta.sort_values("asof").groupby("ticker")[["name", "sector"]].last() if len(meta) else pd.DataFrame()
    return vals, meta


def load_snapshot(con, asof: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    long = pd.read_sql("SELECT ticker, factor, value FROM snapshots WHERE asof=?", con, params=(asof,))
    raw = long.pivot(index="ticker", columns="factor", values="value") if len(long) else pd.DataFrame()
    meta = pd.read_sql("SELECT ticker, name, sector, price, adv20, market_cap FROM meta WHERE asof=?",
                       con, params=(asof,)).set_index("ticker")
    return raw.reindex(meta.index), meta


BAR_FIELDS = ("Open", "High", "Low", "Close", "Volume")


def save_bars(con, bars: dict, tail: int | None = None) -> int:
    """bars: {field: DataFrame(dates x tickers)}. Upserts the last `tail` rows (all if None)."""
    frames = []
    for f in BAR_FIELDS:
        w = bars[f] if tail is None else bars[f].iloc[-tail:]
        frames.append(w.copy().rename_axis("date").reset_index().melt(
            id_vars="date", var_name="ticker", value_name=f.lower()).set_index(["date", "ticker"]))
    long = pd.concat(frames, axis=1).dropna(subset=["close"]).reset_index()
    long["date"] = pd.to_datetime(long["date"]).dt.strftime("%Y-%m-%d")
    with con:
        con.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?)",
                        list(long[["date", "ticker", "open", "high", "low", "close", "volume"]]
                             .itertuples(index=False, name=None)))
    return len(long)


def load_bars(con, start: str | None = None) -> dict[str, pd.DataFrame]:
    q = "SELECT date, ticker, open, high, low, close, volume FROM bars"
    df = pd.read_sql(q + (" WHERE date >= ?" if start else ""), con, params=(start,) if start else ())
    if df.empty:
        return {f: pd.DataFrame() for f in BAR_FIELDS}
    df["date"] = pd.to_datetime(df["date"])
    return {f: df.pivot(index="date", columns="ticker", values=f.lower()).sort_index() for f in BAR_FIELDS}
