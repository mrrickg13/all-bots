"""Paper broker. Fills at the latest price during regular hours; queues otherwise.

A WebullBroker with the same buy/sell/mark interface can replace this later.
"""
from datetime import datetime, timezone

import config
import prices
import sectors
import srtag
from db import DB, now
from watchdog import alive


class PaperBroker:
    def __init__(self, db: DB):
        self.db = db
        if self.db.get("cash") is None:
            self.db.set("cash", config.START_CASH)

    # ----- account -----
    @property
    def cash(self):
        return float(self.db.get("cash"))

    def open_positions(self):
        return self.db.q("SELECT * FROM positions WHERE status='open' ORDER BY entry_ts DESC")

    def equity(self):
        return self.cash + sum(p["qty"] * (p["last"] or p["entry"]) for p in self.open_positions())

    # ----- order intake -----
    def submit(self, username, src_pid, symbol, side, note="", amount=None):
        self.db.x("INSERT INTO orders(ts,username,src_pid,symbol,side,status,note,amount) "
                  "VALUES(?,?,?,?,?,'pending',?,?)", (now(), username, src_pid, symbol, side, note, amount))
        self.process()

    def process(self):
        """Fill any pending orders if the market is open."""
        if not prices.market_open():
            return
        for o in self.db.q("SELECT * FROM orders WHERE status='pending' ORDER BY id"):
            alive()
            px = prices.get_price(o["symbol"])
            if px is None:
                # quote source hiccup: keep retrying. Give up on buys after 30 min; never drop a sell.
                age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(o["ts"])).total_seconds() / 60
                if o["side"] == "buy" and age_min > 30:
                    self._finish(o, "skipped", None, "no price for 30 min")
                elif not self.db.get(f"noprice:{o['id']}"):
                    self.db.set(f"noprice:{o['id']}", 1)
                    self.db.log(f"No price for {o['symbol']} yet - {o['side']} stays queued, retrying", "warn")
                continue
            if o["side"] == "buy":
                self._buy(o, px)
            else:
                self._sell_by_source(o, px)

    def manual_sell(self, position_id):
        """Sell one whole open position now (or at next open if the market is closed)."""
        rows = self.db.q("SELECT * FROM positions WHERE id=? AND status='open'", (position_id,))
        if not rows:
            return {"ok": False, "msg": "position not open"}
        p = rows[0]
        if self.db.q("SELECT 1 FROM orders WHERE status='pending' AND side='sell' AND username=? AND src_pid=?",
                     (p["username"], p["src_pid"])):
            return {"ok": True, "msg": f"{p['symbol']} sell already queued"}
        self.db.log(f"Manual sell requested: {p['symbol']}")
        self.submit(p["username"], p["src_pid"], p["symbol"], "sell", "manual sell")
        still_open = self.db.q("SELECT 1 FROM positions WHERE id=? AND status='open'", (position_id,))
        return {"ok": True, "msg": f"{p['symbol']} " + ("queued for market open" if still_open else "sold")}

    def _finish(self, o, status, px, note):
        self.db.x("UPDATE orders SET status=?, fill_price=?, fill_ts=?, note=? WHERE id=?",
                  (status, px, now(), note or o["note"], o["id"]))
        if status == "skipped":
            self.db.log(f"Skipped {o['side']} {o['symbol']}: {note}", "warn")

    def _buy(self, o, px):
        if len(self.open_positions()) >= config.MAX_OPEN:
            return self._finish(o, "skipped", px, f"max {config.MAX_OPEN} open")
        amt = float(o.get("amount") or config.COPY_SIZE)
        if self.cash < amt:
            return self._finish(o, "skipped", px, "insufficient cash")
        sym = o["symbol"]
        if config.MAX_PER_TRADER > 0 and o["username"] != "form4":
            n = len(self.db.q("SELECT 1 FROM positions WHERE status='open' AND username=?", (o["username"],)))
            if n >= config.MAX_PER_TRADER:
                return self._finish(o, "skipped", px, f"already {n} open from {o['username']} (trader cap)")
        if config.MAX_SYMBOL_TOTAL > 0:
            n = len(self.db.q("SELECT 1 FROM positions WHERE status='open' AND symbol=?", (sym,)))
            if n >= config.MAX_SYMBOL_TOTAL:
                return self._finish(o, "skipped", px, f"already {n} open in {sym} (account cap)")
        grp = sectors.group(sym)
        if grp and config.MAX_GROUP_PCT > 0:
            in_grp = sum(p["qty"] * (p["last"] or p["entry"]) for p in self.open_positions()
                         if self._grp(p) == grp)
            share = (in_grp + amt) / max(self.equity(), 1) * 100
            if share > config.MAX_GROUP_PCT:
                return self._finish(o, "skipped", px,
                                    f"{grp} would be {share:.0f}% of equity (cap {config.MAX_GROUP_PCT:g}%)")
        qty = amt / px
        self.db.set("cash", self.cash - amt)
        ts = now()
        pos_id = self.db.x("INSERT INTO positions(username,src_pid,symbol,qty,entry,entry_ts,last,status,bench_entry,grp) "
                           "VALUES(?,?,?,?,?,?,?,'open',?,?)",
                           (o["username"], o["src_pid"], sym, qty, px, ts, px, self.bench(), grp))
        self._finish(o, "filled", px, o["note"])
        b = srtag.tag(self.db, pos_id, sym, ts)          # shadow tag only; the buy is already done
        self.db.log(f"BUY {o['symbol']} ${amt:.2f} @ {px:.2f} (copying {o['username']})"
                    + (f" [SwingRank: {b}]" if b else ""))

    def _sell_by_source(self, o, px):
        rows = self.db.q("SELECT * FROM positions WHERE status='open' AND username=? AND src_pid=?",
                         (o["username"], o["src_pid"]))
        if not rows:
            return self._finish(o, "skipped", px, "no matching open position")
        self._close(rows[0], px, o["note"] or "trader closed")
        self._finish(o, "filled", px, o["note"])

    def _close(self, p, px, reason):
        proceeds = p["qty"] * px
        pnl = proceeds - p["qty"] * p["entry"]
        self.db.set("cash", self.cash + proceeds)
        self.db.x("UPDATE positions SET status='closed', exit=?, exit_ts=?, exit_reason=?, pnl=?, last=?, "
                  "bench_exit=? WHERE id=?", (px, now(), reason, pnl, px, self.bench(), p["id"]))
        self.db.log(f"SELL {p['symbol']} @ {px:.2f} ({reason}) P/L ${pnl:+.2f}")

    # ----- benchmark / groups -----
    def bench(self, refresh=False):
        """Latest benchmark price (cached in kv for the dashboard)."""
        if refresh or self.db.get("bench_last") is None:
            px = prices.get_price(config.BENCH)
            if px:
                self.db.set("bench_last", px)
                self.db.set("bench_symbol", config.BENCH)
        v = self.db.get("bench_last")
        return float(v) if v else None

    def _grp(self, p):
        if p.get("grp") is None:
            g = sectors.group(p["symbol"])
            if g is not None:
                self.db.x("UPDATE positions SET grp=? WHERE id=?", (g, p["id"]))
            p["grp"] = g
        return p["grp"]

    def backfill_bench(self):
        """Fill benchmark prices for positions opened before benchmarks were tracked."""
        self.bench()
        for p in self.db.q("SELECT id, entry_ts, exit_ts, bench_entry, bench_exit, status FROM positions "
                           "WHERE bench_entry IS NULL OR (status='closed' AND bench_exit IS NULL)"):
            alive()
            if p["bench_entry"] is None:
                v = prices.price_at(config.BENCH, p["entry_ts"])
                if v:
                    self.db.x("UPDATE positions SET bench_entry=? WHERE id=?", (v, p["id"]))
            if p["status"] == "closed" and p["bench_exit"] is None and p["exit_ts"]:
                v = prices.price_at(config.BENCH, p["exit_ts"])
                if v:
                    self.db.x("UPDATE positions SET bench_exit=? WHERE id=?", (v, p["id"]))
        for p in self.db.q("SELECT id, symbol, grp FROM positions WHERE status='open' AND grp IS NULL"):
            self._grp(p)      # industry labels for positions opened before groups existed

    # ----- marking / stops -----
    def mark(self):
        if not prices.market_open():
            return
        self.bench(refresh=True)
        for p in self.open_positions():
            alive()
            px = prices.get_price(p["symbol"])
            if px is None:
                continue
            self.db.x("UPDATE positions SET last=? WHERE id=?", (px, p["id"]))
            if px <= p["entry"] * (1 - config.STOP_LOSS_PCT / 100):
                self._close(dict(p, last=px), px, f"stop -{config.STOP_LOSS_PCT:g}%")
        self.db.x("INSERT INTO equity(ts,equity) VALUES(?,?)", (now(), round(self.equity(), 2)))
