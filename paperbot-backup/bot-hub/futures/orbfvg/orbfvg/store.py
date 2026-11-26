"""SQLite cache for 1-minute bars and the trading calendar. Re-runs cost nothing."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL,
    ts     INTEGER NOT NULL,          -- bar start, unix seconds UTC
    o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL, v REAL NOT NULL,
    PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fetched (
    symbol TEXT NOT NULL,
    month  TEXT NOT NULL,             -- YYYY-MM
    complete INTEGER NOT NULL,        -- 1 once the month is fully in the past
    PRIMARY KEY (symbol, month)
);
CREATE TABLE IF NOT EXISTS calendar (
    date  TEXT PRIMARY KEY,           -- YYYY-MM-DD
    open  TEXT NOT NULL,              -- HH:MM New York
    close TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # bars
    def put_bars(self, symbol: str, rows):
        """rows: iterable of (ts, o, h, l, c, v)."""
        self.db.executemany(
            "INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?)",
            ((symbol, *r) for r in rows),
        )
        self.db.commit()

    def bar_count(self, symbol: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM bars WHERE symbol=?", (symbol,)).fetchone()[0]

    def bar_array(self, symbol: str):
        """All cached bars as an (n, 6) float array: ts, o, h, l, c, v."""
        import pandas as pd
        df = pd.read_sql_query(
            "SELECT ts,o,h,l,c,v FROM bars WHERE symbol=? ORDER BY ts", self.db, params=(symbol,)
        )
        return df.to_numpy(dtype=float)

    # fetch log
    def month_complete(self, symbol: str, month: str) -> bool:
        r = self.db.execute(
            "SELECT complete FROM fetched WHERE symbol=? AND month=?", (symbol, month)
        ).fetchone()
        return bool(r and r[0])

    def mark_month(self, symbol: str, month: str, complete: bool):
        self.db.execute(
            "INSERT OR REPLACE INTO fetched VALUES (?,?,?)", (symbol, month, int(complete))
        )
        self.db.commit()

    # calendar
    def put_calendar(self, rows):
        """rows: iterable of (date, open, close)."""
        self.db.executemany("INSERT OR REPLACE INTO calendar VALUES (?,?,?)", rows)
        self.db.commit()

    def calendar(self) -> dict[str, tuple[str, str]]:
        return {d: (o, c) for d, o, c in self.db.execute("SELECT date, open, close FROM calendar")}
