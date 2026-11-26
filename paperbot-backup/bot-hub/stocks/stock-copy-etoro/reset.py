"""Start the paper account over: fresh cash, no trades. Keeps what the bot has learned about traders.

  python3 reset.py          # shows what would happen
  python3 reset.py --yes    # does it (stop the service first)

Backs up the whole database first (data/before-reset-<date>.db), then:
  cleared: positions, orders, equity curve, activity log, trader-return cache; cash -> START_CASH
  kept:    watchlist, each trader's baseline and already-seen lots (so their existing holdings
           still aren't copied - only lots opened after this), and the hold-time history
"""
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import config


def main():
    path = Path(config.DB_PATH)
    c = sqlite3.connect(path)
    kv = dict(c.execute("SELECT k, v FROM kv").fetchall())
    n = lambda t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    n_open = c.execute("SELECT COUNT(*) FROM positions WHERE status='open'").fetchone()[0]
    print(f"{path}\n  positions {n('positions')} ({n_open} open)"
          f"  orders {n('orders')}  cash {float(kv.get('cash', 0)):.2f} -> {config.START_CASH:.2f}")
    print(f"  kept: {n('watchlist')} watchlist rows, {n('seen')} seen lots, {n('lots')} hold-time rows")
    if "--yes" not in sys.argv:
        print("\nNothing changed. Stop the service, then run:  python3 reset.py --yes")
        return 0
    hb = kv.get("heartbeat")
    if hb and "--force" not in sys.argv:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(hb)).total_seconds()
        if age < 120:
            print(f"\nThe bot checked in {age:.0f}s ago - it is still running. Stop the service first.")
            return 1
    backup = path.with_name(f"before-reset-{datetime.now():%Y%m%d-%H%M%S}.db")
    b = sqlite3.connect(backup)
    c.backup(b)
    b.close()
    for t in ("positions", "orders", "equity", "events", "trader_gain"):
        try:
            c.execute(f"DELETE FROM {t}")
        except sqlite3.OperationalError:
            pass                                   # table not created in this install
    c.execute("DELETE FROM kv WHERE k LIKE 'noprice:%' OR k IN ('trader_gain_ts', 'sr_error')")
    c.execute("INSERT INTO kv(k,v) VALUES('cash',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
              (str(config.START_CASH),))
    c.execute("INSERT INTO events(ts,level,msg) VALUES(?,?,?)",
              (datetime.now(timezone.utc).isoformat(timespec="seconds"), "info",
               f"Paper account reset to ${config.START_CASH:,.0f} - old data saved in {backup.name}"))
    c.commit()
    c.execute("VACUUM")
    print(f"\nReset done. Backup: {backup}\nStart the service again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
