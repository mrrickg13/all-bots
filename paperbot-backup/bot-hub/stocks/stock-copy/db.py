import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS watchlist (
  username TEXT PRIMARY KEY, score REAL, gain REAL, risk INT, drawdown REAL,
  win_ratio REAL, trades INT, us_pct REAL, copiers INT, added_at TEXT, active INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS seen (
  username TEXT, position_id INT, instrument_id INT, symbol TEXT, is_buy INT, us INT,
  first_seen TEXT, PRIMARY KEY (username, position_id));
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, ts TEXT, username TEXT, src_pid INT, symbol TEXT, side TEXT,
  status TEXT, fill_price REAL, fill_ts TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS positions (
  id INTEGER PRIMARY KEY, username TEXT, src_pid INT, symbol TEXT, qty REAL, entry REAL,
  entry_ts TEXT, last REAL, status TEXT, exit REAL, exit_ts TEXT, exit_reason TEXT, pnl REAL);
CREATE TABLE IF NOT EXISTS equity (ts TEXT, equity REAL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS lots (
  username TEXT, position_id INT, symbol TEXT, us INT, is_buy INT, leverage INT, pct REAL,
  open_ts TEXT, first_seen TEXT, closed_seen TEXT, PRIMARY KEY (username, position_id));
"""

_lock = threading.RLock()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path=config.DB_PATH):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        self.c.execute("PRAGMA journal_mode=WAL")
        cols = {r[1] for r in self.c.execute("PRAGMA table_info(positions)")}
        for col in ("bench_entry", "bench_exit", "grp"):
            if col not in cols:   # added Oct 2026: benchmark price at entry/exit, industry group
                self.c.execute(f"ALTER TABLE positions ADD COLUMN {col} {'TEXT' if col == 'grp' else 'REAL'}")
        import srtag
        import tradergain
        srtag.ensure_cols(self.c)   # SwingRank shadow-tag columns (Oct 2026)
        tradergain.ensure(self.c)   # traders' own daily gains (Oct 2026)
        if "amount" not in {r[1] for r in self.c.execute("PRAGMA table_info(orders)")}:
            self.c.execute("ALTER TABLE orders ADD COLUMN amount REAL")   # $ for this buy (conviction sizing)
        self.c.commit()

    def q(self, sql, args=()):
        with _lock:
            return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with _lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur.lastrowid

    def get(self, k, default=None):
        r = self.q("SELECT v FROM kv WHERE k=?", (k,))
        return r[0]["v"] if r else default

    def set(self, k, v):
        self.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    def log(self, msg, level="info"):
        print(f"[{level}] {msg}", flush=True)
        self.x("INSERT INTO events(ts,level,msg) VALUES(?,?,?)", (now(), level, msg))
        self.x("DELETE FROM events WHERE id < (SELECT MAX(id) - 2000 FROM events)")
