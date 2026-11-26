"""The receipts behind a ticker's signals: the actual X posts and congressional trades."""
from __future__ import annotations

import pandas as pd

from . import storage
from .config import db_path


def _table_exists(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def x_posts(ticker: str, asof: str, days: int = 7) -> pd.DataFrame:
    con = storage.connect(db_path())
    try:
        if not _table_exists(con, "x_posts"):
            return pd.DataFrame()
        end = (pd.Timestamp(asof) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        start = (pd.Timestamp(asof) - pd.Timedelta(days=days - 1)).strftime("%Y-%m-%d")
        return pd.read_sql(
            "SELECT id, author, created_at, text FROM x_posts WHERE created_at >= ? AND created_at < ? "
            "AND (',' || cashtags || ',') LIKE ? ORDER BY created_at DESC",
            con, params=(start, end, f"%,{ticker.upper()},%"))
    finally:
        con.close()


def congress_trades(ticker: str, asof: str, days: int = 30) -> pd.DataFrame:
    con = storage.connect(db_path())
    try:
        if not _table_exists(con, "congress_trades"):
            return pd.DataFrame()
        start = (pd.Timestamp(asof) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
        variants = {ticker.upper(), ticker.upper().replace("-", ".")}
        q = ",".join("?" * len(variants))
        return pd.read_sql(
            f"SELECT politician_name, party, chamber, trade_type, amount_low, amount_high, "
            f"transaction_date, disclosure_date FROM congress_trades WHERE UPPER(ticker) IN ({q}) "
            f"AND disclosure_date > ? AND disclosure_date <= ? ORDER BY disclosure_date DESC",
            con, params=(*variants, start, asof))
    finally:
        con.close()
