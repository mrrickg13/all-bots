"""Brokers. PaperBroker simulates fills; WebullBroker trades a real Webull cash account.

Both expose: submit(username, src_pid, symbol, side, note), process(), mark(),
manual_sell(position_id), cash, equity(), open_positions(). Pick one with BROKER=paper|webull.
"""
import math
import os
import secrets
import time
from datetime import datetime, timezone

import config
import prices
from db import DB, now


def make_broker(db, client=None):
    if config.BROKER == "webull":
        return WebullBroker(db, client)
    return PaperBroker(db)


class PaperBroker:
    kind = "paper"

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
    def submit(self, username, src_pid, symbol, side, note=""):
        self.db.x("INSERT INTO orders(ts,username,src_pid,symbol,side,status,note) "
                  "VALUES(?,?,?,?,?,'pending',?)", (now(), username, src_pid, symbol, side, note))
        self.process()

    def process(self):
        """Fill any pending orders if the market is open."""
        if not prices.market_open():
            return
        for o in self.db.q("SELECT * FROM orders WHERE status='pending' ORDER BY id"):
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
        if self.cash < config.COPY_SIZE:
            return self._finish(o, "skipped", px, "insufficient cash")
        qty = config.COPY_SIZE / px
        self.db.set("cash", self.cash - config.COPY_SIZE)
        self.db.x("INSERT INTO positions(username,src_pid,symbol,qty,entry,entry_ts,last,status) "
                  "VALUES(?,?,?,?,?,?,?,'open')",
                  (o["username"], o["src_pid"], o["symbol"], qty, px, now(), px))
        self._finish(o, "filled", px, o["note"])
        self.db.log(f"BUY {o['symbol']} ${config.COPY_SIZE:.0f} @ {px:.2f} (copying {o['username']})")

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
        self.db.x("UPDATE positions SET status='closed', exit=?, exit_ts=?, exit_reason=?, pnl=?, last=? "
                  "WHERE id=?", (px, now(), reason, pnl, px, p["id"]))
        self.db.log(f"SELL {p['symbol']} @ {px:.2f} ({reason}) P/L ${pnl:+.2f}")

    # ----- marking / stops -----
    def mark(self):
        if not prices.market_open():
            return
        for p in self.open_positions():
            px = prices.get_price(p["symbol"])
            if px is None:
                continue
            self.db.x("UPDATE positions SET last=? WHERE id=?", (px, p["id"]))
            if px <= p["entry"] * (1 - config.STOP_LOSS_PCT / 100):
                self._close(dict(p, last=px), px, f"stop -{config.STOP_LOSS_PCT:g}%")
        self.db.x("INSERT INTO equity(ts,equity) VALUES(?,?)", (now(), round(self.equity(), 2)))


# =====================================================================================
# Live: Webull
# =====================================================================================
ORDER_COLS = {
    "client_order_id": "TEXT", "broker_order_id": "TEXT", "stage": "TEXT", "attempt": "INT",
    "qty": "REAL", "amount": "REAL", "limit_price": "REAL", "ref_price": "REAL",
    "filled_qty": "REAL", "sent_ts": "TEXT", "cancel_reason": "TEXT",
}
OPEN_STATES = ("PENDING", "SUBMITTED", "PARTIAL_FILLED", "")


def et_date(ts=None):
    d = datetime.fromisoformat(ts) if ts else datetime.now(timezone.utc)
    return d.astimezone(prices.ET).date().isoformat()


def _qty_close(a, b):
    return abs(a - b) <= max(1e-4, 0.001 * max(abs(a), abs(b)))


class WebullBroker:
    """Same interface as PaperBroker; orders go to Webull, positions come only from confirmed fills.

    Order rows: status 'pending' while open (stage 'queued' = not sent yet, 'sent' = at Webull),
    then filled | partial | rejected | cancelled | expired | skipped | dry_run.
    """
    kind = "webull"

    def __init__(self, db: DB, client=None):
        self.db = db
        self._client = client
        self._client_retry = 0.0
        self._bal, self._bal_ts = None, 0.0
        cols = {r["name"] for r in db.q("PRAGMA table_info(orders)")}
        for c, t in ORDER_COLS.items():
            if c not in cols:
                db.x(f"ALTER TABLE orders ADD COLUMN {c} {t}")
        db.x("CREATE UNIQUE INDEX IF NOT EXISTS orders_coid ON orders(client_order_id)")
        if not db.get("coid_tag"):           # makes ids unique even if data/ is ever wiped
            db.set("coid_tag", secrets.token_hex(2))
        db.set("broker_mode", "LIVE" if config.LIVE else "DRY-RUN")

    # ------------------------------------------------------------ connection
    @property
    def client(self):
        if self._client is None and time.time() >= self._client_retry:
            try:
                from webull_client import WebullClient
                self._client = WebullClient()
                self.db.set("broker_error", "")
                self.db.log(f"Webull connected ({config.WEBULL_ENV}, account ...{str(self._client.account_id)[-4:]}, "
                            f"{'LIVE' if config.LIVE else 'DRY RUN - no orders sent'})")
            except Exception as e:
                self._client_retry = time.time() + 300
                if self.db.get("broker_error") != str(e):
                    self.db.log(f"Webull unavailable: {e} (retrying every 5 min)", "error")
                self.db.set("broker_error", str(e))
        return self._client

    def balance(self, refresh=False):
        if self.client is None:
            return None
        if refresh or self._bal is None or time.time() - self._bal_ts > 30:
            from webull_client import WebullError
            try:
                self._bal, self._bal_ts = self.client.balance(), time.time()
                for k in ("settled_cash", "unsettled_cash", "buying_power", "net_liq", "day_pnl"):
                    self.db.set(f"wb_{k}", round(self._bal[k], 2))
                self.db.set("cash", round(self._bal["settled_cash"], 2))
                self.db.set("wb_balance_ts", now())
            except WebullError as e:
                self.db.log(f"Webull balance failed: {e}", "warn")
                return None
        return self._bal

    # ------------------------------------------------------------ account
    @property
    def cash(self):
        b = self.balance()
        return b["settled_cash"] if b else float(self.db.get("cash") or 0)

    def open_positions(self):
        return self.db.q("SELECT * FROM positions WHERE status='open' ORDER BY entry_ts DESC")

    def equity(self):
        b = self.balance()
        return b["net_liq"] if b else 0.0

    # ------------------------------------------------------------ intake
    def _coid(self, username, src_pid, side, attempt):
        src = "f4" if username == "form4" else username[:2]
        tag = side[0] if side == "buy" else f"s{attempt}"
        return f"{src}{self.db.get('coid_tag')}-{src_pid}-{tag}"[:32]

    def _orders_for(self, username, src_pid, side):
        return self.db.q("SELECT * FROM orders WHERE username=? AND src_pid=? AND side=? ORDER BY id",
                         (username, src_pid, side))

    def submit(self, username, src_pid, symbol, side, note=""):
        prior = self._orders_for(username, src_pid, side)
        if side == "buy" and prior:
            self.db.log(f"Ignored duplicate buy for {symbol} (signal {src_pid} already has an order)", "warn")
            return
        if side == "sell":
            if any(o["status"] == "pending" for o in prior):
                return
            today = et_date()
            if not config.LIVE and any(o["status"] == "dry_run" and et_date(o["ts"]) == today for o in prior):
                return
            rej = [o for o in prior if o["status"] == "rejected" and et_date(o["ts"]) == today]
            if len(rej) >= config.MAX_SELL_ATTEMPTS:
                if self.db.get(f"sellstuck:{src_pid}") != today:
                    self.db.set(f"sellstuck:{src_pid}", today)
                    self.db.log(f"{symbol}: {len(rej)} sells rejected today - not retrying until tomorrow. "
                                f"Sell it in the Webull app if needed.", "error")
                return
        attempt = len(prior) + 1
        self.db.x("INSERT INTO orders(ts,username,src_pid,symbol,side,status,note,client_order_id,stage,attempt) "
                  "VALUES(?,?,?,?,?,'pending',?,?,'queued',?)",
                  (now(), username, src_pid, symbol, side, note,
                   self._coid(username, src_pid, side, attempt), attempt))
        self.process()

    def manual_sell(self, position_id):
        rows = self.db.q("SELECT * FROM positions WHERE id=? AND status='open'", (position_id,))
        if not rows:
            return {"ok": False, "msg": "position not open"}
        p = rows[0]
        if self.db.q("SELECT 1 FROM orders WHERE status='pending' AND side='sell' AND username=? AND src_pid=?",
                     (p["username"], p["src_pid"])):
            return {"ok": True, "msg": f"{p['symbol']} sell already working"}
        self.db.log(f"Manual sell requested: {p['symbol']}")
        self.submit(p["username"], p["src_pid"], p["symbol"], "sell", "manual sell")
        o = self.db.q("SELECT * FROM orders WHERE side='sell' AND username=? AND src_pid=? ORDER BY id DESC LIMIT 1",
                      (p["username"], p["src_pid"]))
        st = (o[0]["status"], o[0]["stage"]) if o else ("", "")
        msg = {("filled", "done"): "sold", ("pending", "sent"): "sell sent to Webull",
               ("pending", "queued"): "queued for market open"}.get(st, (o[0]["note"] if o else "not sent"))
        return {"ok": st[0] in ("filled", "pending", "dry_run"), "msg": f"{p['symbol']} {msg}"}

    # ------------------------------------------------------------ main step
    def process(self):
        if self.client is not None:
            for o in self.db.q("SELECT * FROM orders WHERE status='pending' AND stage='sent' ORDER BY id"):
                self._poll(o)
        if not prices.market_open():
            return
        for o in self.db.q("SELECT * FROM orders WHERE status='pending' AND stage='queued' ORDER BY id"):
            if o["side"] == "buy":
                self._try_buy(o)
            else:
                self._try_sell(o)

    def _set(self, o, **kw):
        self.db.x(f"UPDATE orders SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), o["id"]))
        o.update(kw)

    def _finish(self, o, status, px=None, note=None):
        self._set(o, status=status, stage="done", fill_price=px, fill_ts=now(), note=note or o["note"])
        if status in ("skipped", "rejected"):
            self.db.log(f"{status.title()} {o['side']} {o['symbol']}: {note}", "warn" if status == "skipped" else "error")

    def _age_min(self, ts):
        return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 60

    # ------------------------------------------------------------ buys
    def _try_buy(self, o):
        ref = prices.get_price(o["symbol"])
        if ref is None or self.client is None:
            what = "no price" if ref is None else "Webull offline"
            if self._age_min(o["ts"]) > 30:
                return self._block(o, f"{what} for 30 min")
            if not self.db.get(f"wait:{o['id']}"):
                self.db.set(f"wait:{o['id']}", 1)
                self.db.log(f"{what} for {o['symbol']} yet - buy stays queued, retrying", "warn")
            return
        from webull_client import WebullError
        try:
            q = self.client.quote(o["symbol"])
        except WebullError:
            q = None
        ok, why, plan = self.can_buy(o, ref, q)
        if not ok:
            return self._block(o, why)
        desc = (f"${plan['amount']:.2f} (dollar amount)" if plan.get("amount")
                else f"{plan['qty']:g} sh @ limit {plan['limit']:.2f}")
        if not config.LIVE:
            self._set(o, ref_price=ref, amount=plan.get("amount"), qty=plan.get("qty"), limit_price=plan.get("limit"))
            why = o["note"]
            self._finish(o, "dry_run", ref, f"would buy {desc}")
            self.db.log(f"DRY RUN would buy {o['symbol']} {desc} (ref {ref:.2f}, {why})")
            return
        self._set(o, stage="sent", sent_ts=now(), ref_price=ref, amount=plan.get("amount"),
                  qty=plan.get("qty"), limit_price=plan.get("limit"))
        self._send(o)

    def _block(self, o, why):
        self.db.set("last_block", f"{now()}|{o['symbol']}|{why}")
        self._finish(o, "skipped", None, f"blocked: {why}")

    def _inflight_buys(self):
        return self.db.q("SELECT * FROM orders WHERE status='pending' AND stage='sent' AND side='buy'")

    def buys_today(self):
        today, n = et_date(), 0
        for o in self.db.q("SELECT * FROM orders WHERE side='buy' AND (status IN ('filled','partial','dry_run') "
                           "OR (status='pending' AND stage='sent'))"):
            if et_date(o["sent_ts"] or o["fill_ts"] or o["ts"]) == today:
                n += 1
        return n

    def loss_today(self, bal=None):
        """$ lost today, as a positive number: the worse of Webull's day P/L and the bot's own count
        (realized today + open P/L of positions bought today). Older positions' moves today are in Webull's figure."""
        today = et_date()
        realized = sum(p["pnl"] or 0 for p in self.db.q("SELECT * FROM positions WHERE status='closed'")
                       if p["exit_ts"] and et_date(p["exit_ts"]) == today)
        open_pl = sum(p["qty"] * ((p["last"] or p["entry"]) - p["entry"]) for p in self.open_positions()
                      if et_date(p["entry_ts"]) == today)
        local = -(realized + open_pl)
        broker = -(bal["day_pnl"]) if bal else 0.0
        return max(local, broker, 0.0)

    def can_buy(self, o, ref, q):
        """All buy rails in one place. Returns (ok, reason, plan). Order matters only for which reason shows."""
        if os.path.exists(config.KILL_FILE):
            return False, f"kill file {config.KILL_FILE}", None
        if self.db.get("reconcile_state") == "mismatch":
            return False, "reconcile mismatch (run: python3 main.py reconcile)", None
        bal = self.balance(refresh=True)
        if bal is None:
            return False, "Webull balance unavailable", None
        n_open = len(self.open_positions()) + len(self._inflight_buys())
        if n_open >= config.MAX_OPEN:
            return False, f"max {config.MAX_OPEN} open", None
        if self.buys_today() >= config.MAX_BUYS_PER_DAY:
            return False, f"max {config.MAX_BUYS_PER_DAY} buys/day", None
        loss = self.loss_today(bal)
        if loss >= config.MAX_DAILY_LOSS:
            return False, f"daily loss ${loss:.2f} >= ${config.MAX_DAILY_LOSS:g}", None
        if q is None:
            if config.REQUIRE_BROKER_QUOTE:
                return False, "no Webull quote", None
            px = ref
        else:
            px = q["ask"] if q.get("ask") else q["price"]
            drift = abs(px / ref - 1) * 100
            if drift >= config.MAX_PRICE_DRIFT_PCT:
                return False, f"price drift {drift:.1f}% (Webull {px:.2f} vs ref {ref:.2f})", None
        mode = config.SIZING if config.SIZING in ("amount", "shares") else "amount"
        if o.get("amount") == -1:            # amount order already rejected for this signal -> shares
            mode = "shares"
        if mode == "amount":
            plan = {"amount": round(config.COPY_SIZE, 2)}
            cost = plan["amount"]
        else:
            if px > config.MAX_ONE_SHARE:
                return False, f"1 share ${px:.2f} > MAX_ONE_SHARE ${config.MAX_ONE_SHARE:g}", None
            qty = max(1, math.floor(config.COPY_SIZE / px))
            limit = round(px * (1 + config.LIMIT_PAD_PCT / 100), 2 if px >= 1 else 4)
            plan = {"qty": qty, "limit": limit}
            cost = qty * limit
        exposure = sum(p["qty"] * p["entry"] for p in self.open_positions()) + \
            sum((b["amount"] or 0) or (b["qty"] or 0) * (b["limit_price"] or 0) for b in self._inflight_buys())
        if exposure + cost > config.START_CASH + 0.01:
            return False, f"exposure ${exposure:.2f} + ${cost:.2f} > START_CASH ${config.START_CASH:g}", None
        settled = bal["settled_cash"]
        if not bal.get("has_settled_field", True) and config.WEBULL_ENV != "sandbox":
            return False, "Webull balance has no settled_cash field", None
        avail = min(settled, bal["buying_power"]) if bal["buying_power"] > 0 else settled
        if avail < cost:
            return False, f"settled cash ${avail:.2f} < ${cost:.2f}", None
        return True, "", plan

    # ------------------------------------------------------------ sells
    def _try_sell(self, o):
        pos = self.db.q("SELECT * FROM positions WHERE status='open' AND username=? AND src_pid=?",
                        (o["username"], o["src_pid"]))
        if not pos:
            return self._finish(o, "skipped", None, "no matching open position")
        p = pos[0]
        if not config.LIVE:
            self._finish(o, "dry_run", None, f"would sell {p['qty']:g} sh ({o['note']})")
            self.db.log(f"DRY RUN would sell {p['symbol']} ({o['note']})")
            return
        if self.client is None:
            return                                   # sells never drop; retry next loop
        from webull_client import WebullError, fmt_qty
        try:
            held = self.client.positions().get(p["symbol"])
        except WebullError as e:
            self.db.log(f"Sell {p['symbol']} waiting: Webull positions failed ({e})", "warn")
            return
        if not held or held["qty"] <= 0:
            self._flag_mismatch([(p["symbol"], 0.0, p["qty"])])
            return self._finish(o, "rejected", None, "Webull shows no shares - not selling")
        if _qty_close(held["qty"], p["qty"]):
            qty, qty_str = held["qty"], held["qty_str"]
        else:                                        # never sell more than we bought or more than exists
            self._flag_mismatch([(p["symbol"], held["qty"], p["qty"])])
            qty = min(held["qty"], p["qty"])
            qty_str = fmt_qty(qty)
        self._set(o, stage="sent", sent_ts=now(), qty=qty)
        o["_qty_str"] = qty_str
        self._send(o)

    # ------------------------------------------------------------ Webull I/O
    def _send(self, o):
        from webull_client import OrderRejected, WebullError
        kw = {}
        if o["side"] == "buy":
            if o.get("amount") and o["amount"] > 0:
                kw = {"amount": o["amount"]}
            else:
                kw = {"qty": o["qty"], "limit_price": o["limit_price"]}
        else:
            kw = {"qty": o.get("_qty_str") or o["qty"]}
        try:
            oid = self.client.place(o["client_order_id"], o["symbol"], o["side"], **kw)
            self._set(o, broker_order_id=oid or o.get("broker_order_id"))
            what = f"${kw['amount']:.2f}" if "amount" in kw else f"{kw['qty']} sh" + \
                (f" @ {kw['limit_price']:.2f}" if kw.get("limit_price") else " mkt")
            self.db.log(f"SENT {o['side'].upper()} {o['symbol']} {what} -> Webull {oid or '?'} ({o['client_order_id']})")
        except OrderRejected as e:
            text = f"{e.code} {e.msg}".lower()
            if "duplicate" in text or "already exist" in text or "repeat" in text:
                self.db.log(f"{o['client_order_id']} already at Webull - tracking it", "warn")
                return
            if o["side"] == "buy" and "amount" in kw and config.SIZING == "auto":
                n = int(self.db.get("amount_rejects") or 0) + 1
                self.db.set("amount_rejects", n)
                self.db.log(f"Dollar-amount buy of {o['symbol']} rejected ({e}); trying whole shares", "warn")
                self._set(o, stage="queued", amount=-1, client_order_id=o["client_order_id"] + "q")
                return self._try_buy(o)
            self._finish(o, "rejected", None, f"Webull: {e}")
        except WebullError as e:
            # unknown whether Webull got it: _poll looks it up by client_order_id and re-sends only if absent
            self.db.log(f"Send {o['symbol']} uncertain ({e}) - will check {o['client_order_id']}", "warn")

    def _poll(self, o):
        from webull_client import OrderRejected, WebullError
        try:
            st = self.client.order(o["client_order_id"])
        except (WebullError, OrderRejected) as e:
            if isinstance(e, OrderRejected) and self._age_min(o["sent_ts"]) > 10:
                self.db.log(f"Order check {o['client_order_id']} keeps failing ({e}) - giving up; "
                            f"reconcile will flag any hidden fill", "error")
                self._finish(o, "expired", None, f"lookup failed: {e}")
                return self.reconcile()
            self.db.log(f"Order check {o['client_order_id']} failed: {e}", "warn")
            return
        if st is None:
            if self._age_min(o["sent_ts"]) < 1:
                return
            if not prices.market_open():
                return self._finish(o, "expired", None, "never reached Webull; market closed")
            tries = int(self.db.get(f"resend:{o['id']}") or 0)
            if tries >= 3:       # can't confirm either way: stop, and let reconcile catch a hidden fill
                self.db.log(f"{o['client_order_id']} still not visible at Webull after 3 re-sends - "
                            f"giving up; check the Webull app", "error")
                self._finish(o, "expired", None, "unconfirmed at Webull")
                return self.reconcile()
            self.db.set(f"resend:{o['id']}", tries + 1)
            self.db.log(f"{o['client_order_id']} not found at Webull - re-sending same id", "warn")
            if o["side"] == "sell":
                o["_qty_str"] = None
            return self._send(o)
        if st["order_id"] and st["order_id"] != o.get("broker_order_id"):
            self._set(o, broker_order_id=st["order_id"])
        s = st["status"]
        if s == "FILLED":
            return self._apply_fill(o, st, "filled")
        if s == "FAILED":
            return self._finish(o, "rejected", None, "Webull: order failed")
        if s == "CANCELLED":
            if st["filled_qty"] > 0:
                return self._apply_fill(o, st, "partial")
            return self._finish(o, "cancelled" if o.get("cancel_reason") == "manual" else "expired", None,
                                "unfilled at close" if o["side"] == "buy" else "sell unfilled - will retry")
        if s in OPEN_STATES and not prices.market_open() and not o.get("cancel_reason"):
            try:
                self.client.cancel(o["client_order_id"])
                self._set(o, cancel_reason="close")
                self.db.log(f"Cancelling unfilled {o['side']} {o['symbol']} after close")
            except (WebullError, OrderRejected) as e:
                self.db.log(f"Cancel {o['client_order_id']} failed: {e}", "warn")

    def _apply_fill(self, o, st, status):
        qty, px = st["filled_qty"], st["filled_price"]
        self._set(o, filled_qty=qty)
        self._bal = None
        if o["side"] == "buy":
            if qty <= 0 or px <= 0:
                return self._finish(o, "expired", None, "no fill")
            self.db.x("INSERT INTO positions(username,src_pid,symbol,qty,entry,entry_ts,last,status) "
                      "VALUES(?,?,?,?,?,?,?,'open')",
                      (o["username"], o["src_pid"], o["symbol"], qty, px, now(), px))
            self._finish(o, status, px, o["note"])
            slip = f", {((px / o['ref_price']) - 1) * 100:+.2f}% vs ref" if o.get("ref_price") else ""
            self.db.log(f"LIVE BUY {o['symbol']} {qty:g} sh @ {px:.2f} = ${qty * px:.2f}{slip} "
                        f"({status}, Webull {o.get('broker_order_id') or st['order_id']})")
            return
        rows = self.db.q("SELECT * FROM positions WHERE status='open' AND username=? AND src_pid=?",
                         (o["username"], o["src_pid"]))
        self._finish(o, status, px, o["note"])
        if not rows:
            self.db.log(f"Sell fill for {o['symbol']} but no open position in DB", "error")
            return
        p = rows[0]
        reason = o["note"] or "sell"
        if qty >= p["qty"] - 1e-6 or _qty_close(qty, p["qty"]):
            pnl = p["qty"] * (px - p["entry"])
            self.db.x("UPDATE positions SET status='closed', exit=?, exit_ts=?, exit_reason=?, pnl=?, last=? "
                      "WHERE id=?", (px, now(), reason, pnl, px, p["id"]))
            self.db.log(f"LIVE SELL {p['symbol']} {p['qty']:g} sh @ {px:.2f} ({reason}) P/L ${pnl:+.2f}")
        else:                                        # partial: book the sold part, keep the rest open
            pnl = qty * (px - p["entry"])
            self.db.x("UPDATE positions SET qty=? WHERE id=?", (p["qty"] - qty, p["id"]))
            self.db.x("INSERT INTO positions(username,src_pid,symbol,qty,entry,entry_ts,last,status,exit,exit_ts,"
                      "exit_reason,pnl) VALUES(?,?,?,?,?,?,?,'closed',?,?,?,?)",
                      (p["username"], p["src_pid"], p["symbol"], qty, p["entry"], p["entry_ts"], px, px, now(),
                       reason + " (partial)", pnl))
            self.db.log(f"LIVE SELL partial {p['symbol']} {qty:g}/{p['qty']:g} sh @ {px:.2f} P/L ${pnl:+.2f}; "
                        f"rest stays open", "warn")

    # ------------------------------------------------------------ marks / stops
    def mark(self):
        if not prices.market_open():
            return
        from webull_client import WebullError
        stop = config.STOP_LOSS_PCT / 100
        for p in self.open_positions():
            px = prices.get_price(p["symbol"])
            if px is None:
                continue
            self.db.x("UPDATE positions SET last=? WHERE id=?", (px, p["id"]))
            if px > p["entry"] * (1 - stop):
                continue
            if self.db.q("SELECT 1 FROM orders WHERE status='pending' AND side='sell' AND username=? AND src_pid=?",
                         (p["username"], p["src_pid"])):
                continue
            if self.client is not None:              # don't sell real shares on one bad Yahoo print
                try:
                    q = self.client.quote(p["symbol"])
                except WebullError:
                    q = None
                if q and q["price"] > p["entry"] * (1 - stop):
                    continue
            self.db.log(f"{p['symbol']}: stop -{config.STOP_LOSS_PCT:g}% hit at {px:.2f} -> selling")
            self.submit(p["username"], p["src_pid"], p["symbol"], "sell", f"stop -{config.STOP_LOSS_PCT:g}%")
        b = self.balance(refresh=True)
        if b:
            self.db.x("INSERT INTO equity(ts,equity) VALUES(?,?)", (now(), round(b["net_liq"], 2)))

    # ------------------------------------------------------------ reconcile
    def _flag_mismatch(self, diffs):
        detail = "; ".join(f"{s}: Webull {w:g} vs bot {l:g}" for s, w, l in diffs)
        self.db.set("reconcile_state", "mismatch")
        self.db.set("reconcile_detail", detail)
        self.db.set("reconcile_mismatches", int(self.db.get("reconcile_mismatches") or 0) + 1)
        self.db.log(f"RECONCILE MISMATCH - new buys stopped. {detail}", "error")

    def reconcile(self, clear=False):
        """Webull positions vs local open positions. Mismatch latches until `main.py reconcile` comes back clean."""
        self.db.set("reconcile_ts", now())
        if self.client is None:
            self.db.set("reconcile_last", "unknown: Webull offline")
            return None
        from webull_client import WebullError
        try:
            held = self.client.positions()
        except WebullError as e:
            self.db.set("reconcile_last", f"unknown: {e}")
            return None
        local = {}
        for p in self.open_positions():
            local[p["symbol"]] = local.get(p["symbol"], 0.0) + p["qty"]
        busy = {o["symbol"] for o in self.db.q("SELECT symbol FROM orders WHERE status='pending' AND stage='sent'")}
        diffs = [(s, held.get(s, {}).get("qty", 0.0), local.get(s, 0.0)) for s in sorted(set(held) | set(local))
                 if s not in busy and not _qty_close(held.get(s, {}).get("qty", 0.0), local.get(s, 0.0))]
        if diffs:
            self.db.set("reconcile_last", "mismatch")
            self._flag_mismatch(diffs)
            return False
        self.db.set("reconcile_last", f"ok ({len(local)} positions)")
        if self.db.get("reconcile_state") == "mismatch" and not clear:
            return True                               # clean now, but stays latched until cleared by hand
        if self.db.get("reconcile_state") == "mismatch":
            self.db.log("Reconcile clean - mismatch cleared, buys re-enabled")
        self.db.set("reconcile_state", "ok")
        self.db.set("reconcile_detail", "")
        return True
