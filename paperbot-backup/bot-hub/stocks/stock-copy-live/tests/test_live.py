"""WebullBroker against a fake Webull. Run: python3 -m unittest discover -s tests -v"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["BROKER"] = "webull"

import config  # noqa: E402
import prices  # noqa: E402
from broker import PaperBroker, WebullBroker  # noqa: E402
from db import DB  # noqa: E402
from webull_client import OrderRejected, WebullError, fmt_qty  # noqa: E402


class FakeWebull:
    """Behaves like WebullClient. Knobs: fill ('fill'|'partial'|'none'), reject, timeout, reject_amount."""

    def __init__(self, cash=500.0):
        self.account_id = "TEST1234"
        self.settled, self.unsettled, self.day_pnl = cash, 0.0, 0.0
        self.held, self.orders, self.placed, self.cancels = {}, {}, [], []
        self.quotes = {}
        self.fill, self.reject, self.timeout, self.reject_amount = "fill", None, None, False

    # account
    def balance(self):
        mv = sum(h["qty"] * self.quotes.get(s, {}).get("price", h["cost"]) for s, h in self.held.items())
        return {"settled_cash": self.settled, "unsettled_cash": self.unsettled, "cash_balance": self.settled,
                "buying_power": self.settled + self.unsettled, "net_liq": self.settled + self.unsettled + mv,
                "day_pnl": self.day_pnl, "has_settled_field": True}

    def positions(self):
        return {s: dict(h, qty_str=fmt_qty(h["qty"])) for s, h in self.held.items() if h["qty"] > 0}

    def quote(self, symbol):
        return self.quotes.get(symbol)

    # orders
    def place(self, coid, symbol, side, *, amount=None, qty=None, limit_price=None):
        self.placed.append({"coid": coid, "symbol": symbol, "side": side, "amount": amount, "qty": qty,
                            "limit": limit_price})
        if coid in self.orders:
            raise OrderRejected("DUPLICATE_CLIENT_ORDER_ID", "duplicate client order id")
        if amount is not None and self.reject_amount:
            raise OrderRejected("NOT_SUPPORT_FRACTIONAL", "symbol not eligible for amount orders")
        if self.reject:
            raise OrderRejected("INSUFFICIENT_BUYING_POWER", self.reject)
        if self.timeout == "lost":                 # request never reached Webull
            raise WebullError("ReadTimeout")
        px = self.quotes[symbol]["ask"] if side == "buy" else self.quotes[symbol]["bid"]
        q = float(qty) if qty is not None else round(amount / px, 5)
        self.orders[coid] = {"status": "SUBMITTED", "order_id": f"WB{len(self.orders) + 1:04d}", "filled_qty": 0.0,
                             "filled_price": 0.0, "total_qty": q, "symbol": symbol, "side": side, "px": px}
        if self.fill == "fill":
            self._exec(coid, q)
        elif self.fill == "partial":
            self._exec(coid, round(q / 2, 5))
        if self.timeout == "after":                # reached Webull, response lost
            raise WebullError("ReadTimeout")
        return self.orders[coid]["order_id"]

    def _exec(self, coid, q):
        o = self.orders[coid]
        o["filled_qty"], o["filled_price"] = q, o["px"]
        o["status"] = "FILLED" if abs(q - o["total_qty"]) < 1e-9 else "PARTIAL_FILLED"
        h = self.held.setdefault(o["symbol"], {"qty": 0.0, "cost": o["px"], "last": o["px"]})
        if o["side"] == "buy":
            h["qty"] += q
            self.settled -= q * o["px"]
        else:
            h["qty"] -= q
            self.unsettled += q * o["px"]

    def order(self, coid):
        o = self.orders.get(coid)
        return None if o is None else {k: o[k] for k in ("status", "order_id", "filled_qty", "filled_price", "total_qty")}

    def cancel(self, coid):
        self.cancels.append(coid)
        if self.orders[coid]["status"] in ("SUBMITTED", "PARTIAL_FILLED"):
            self.orders[coid]["status"] = "CANCELLED"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.defaults = {k: getattr(config, k) for k in (
            "LIVE", "KILL_FILE", "MAX_OPEN", "MAX_BUYS_PER_DAY", "MAX_DAILY_LOSS", "MAX_PRICE_DRIFT_PCT",
            "SIZING", "MAX_ONE_SHARE", "COPY_SIZE", "START_CASH", "STOP_LOSS_PCT", "REQUIRE_BROKER_QUOTE",
            "WEBULL_ENV", "MOCK", "WEBULL_APP_SECRET")}
        config.LIVE, config.MOCK = True, False
        config.KILL_FILE = os.path.join(self.tmp.name, "STOP")
        config.MAX_OPEN, config.MAX_BUYS_PER_DAY, config.MAX_DAILY_LOSS = 25, 5, 50
        config.MAX_PRICE_DRIFT_PCT, config.SIZING, config.MAX_ONE_SHARE = 3, "amount", 30
        config.COPY_SIZE, config.START_CASH, config.STOP_LOSS_PCT = 20, 500, 15
        config.REQUIRE_BROKER_QUOTE, config.WEBULL_ENV = True, "prod"
        config.WEBULL_APP_SECRET = "S3CR3T-never-logged"
        self.open = True
        self.yahoo = {"PED": 10.0, "HEI": 296.0, "GME": 25.0}
        self._mo, self._gp = prices.market_open, prices.get_price
        prices.market_open = lambda now=None: self.open
        prices.get_price = lambda s: self.yahoo.get(s)
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.wb = FakeWebull()
        for s, px in self.yahoo.items():
            self.quote(s, px)
        self.b = WebullBroker(self.db, self.wb)
        self.sid = 0

    def tearDown(self):
        prices.market_open, prices.get_price = self._mo, self._gp
        for k, v in self.defaults.items():
            setattr(config, k, v)
        events = " ".join(e["msg"] for e in self.db.q("SELECT msg FROM events"))
        self.assertNotIn("S3CR3T", events)
        self.db.c.close()
        self.tmp.cleanup()

    def quote(self, s, px, ask=None):
        self.wb.quotes[s] = {"price": px, "bid": round(px * 0.999, 4), "ask": ask or round(px * 1.001, 4)}

    def signal(self, sym="PED"):
        self.sid += 1
        self.b.submit("form4", self.sid, sym, "buy", "insider cluster")
        return self.sid

    def order(self, sid=None, side="buy"):
        sid = sid or self.sid
        return self.db.q("SELECT * FROM orders WHERE src_pid=? AND side=? ORDER BY id DESC", (sid, side))[0]

    def positions(self, status="open"):
        return self.db.q("SELECT * FROM positions WHERE status=?", (status,))

    def age_sent(self, minutes=2):
        ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        self.db.x("UPDATE orders SET sent_ts=? WHERE stage='sent'", (ts,))


class Fills(Base):
    def test_dry_run_sends_nothing(self):
        config.LIVE = False
        self.signal()
        o = self.order()
        self.assertEqual(o["status"], "dry_run")
        self.assertIn("would buy $20.00", o["note"])
        self.assertEqual(self.wb.placed, [])
        self.assertEqual(self.positions(), [])

    def test_amount_fill_writes_position_from_fill(self):
        self.signal()
        o = self.order()
        self.assertEqual(self.wb.placed[0]["amount"], 20)       # sent as $ amount
        self.assertEqual(o["status"], "pending")                # not filled until confirmed
        self.assertEqual(self.positions(), [])
        self.b.process()                                        # poll confirms
        o = self.order()
        self.assertEqual(o["status"], "filled")
        self.assertEqual(o["broker_order_id"], "WB0001")
        p = self.positions()[0]
        self.assertAlmostEqual(p["entry"], 10.01)               # Webull fill price, not Yahoo
        self.assertAlmostEqual(p["qty"], round(20 / 10.01, 5))

    def test_coid_format_and_unique_tag(self):
        self.signal()
        coid = self.order()["client_order_id"]
        tag = self.db.get("coid_tag")
        self.assertEqual(coid, f"f4{tag}-1-b")
        self.assertLessEqual(len(coid), 32)

    def test_shares_sizing(self):
        config.SIZING = "shares"
        self.quote("PED", 9.94, ask=9.95)
        self.signal("PED")                                      # ask 9.95 -> 2 shares, limit ask+0.5%
        pl = self.wb.placed[0]
        self.assertEqual(pl["qty"], 2)
        self.assertAlmostEqual(pl["limit"], round(9.95 * 1.005, 2))
        self.signal("GME")                                      # $25 -> 1 share (<= MAX_ONE_SHARE)
        self.assertEqual(self.wb.placed[1]["qty"], 1)
        self.signal("HEI")                                      # $296 -> skipped
        o = self.order()
        self.assertEqual(o["status"], "skipped")
        self.assertIn("MAX_ONE_SHARE", o["note"])

    def test_auto_falls_back_to_shares_when_amount_rejected(self):
        config.SIZING = "auto"
        self.quote("PED", 9.94, ask=9.95)
        self.wb.reject_amount = True
        self.signal("PED")
        self.assertEqual([p["amount"] for p in self.wb.placed], [20, None])
        self.assertEqual(self.wb.placed[1]["coid"], self.wb.placed[0]["coid"] + "q")
        self.b.process()
        self.assertEqual(self.order()["status"], "filled")
        self.assertEqual(self.positions()[0]["qty"], 2)
        self.assertEqual(self.db.get("amount_rejects"), "1")

    def test_partial_fill_at_close(self):
        self.wb.fill = "partial"
        self.signal()
        self.b.process()
        self.assertEqual(self.order()["status"], "pending")     # still working while market open
        self.open = False
        self.b.process()                                        # after close: cancel the rest
        self.assertEqual(self.wb.cancels, [self.order()["client_order_id"]])
        self.b.process()
        o = self.order()
        self.assertEqual(o["status"], "partial")
        self.assertAlmostEqual(self.positions()[0]["qty"], round(round(20 / 10.01, 5) / 2, 5))

    def test_unfilled_buy_expires_at_close(self):
        self.wb.fill = "none"
        self.signal()
        self.open = False
        self.b.process()
        self.b.process()
        self.assertEqual(self.order()["status"], "expired")
        self.assertEqual(self.positions(), [])

    def test_reject(self):
        self.wb.reject = "insufficient buying power"
        self.signal()
        o = self.order()
        self.assertEqual(o["status"], "rejected")
        self.assertIn("INSUFFICIENT_BUYING_POWER", o["note"])
        self.assertEqual(self.positions(), [])

    def test_timeout_request_lost_resends_same_id(self):
        self.wb.timeout = "lost"
        self.signal()
        self.assertEqual(self.order()["status"], "pending")
        self.wb.timeout = None
        self.b.process()                                        # < 1 min: wait
        self.assertEqual(len(self.wb.placed), 1)
        self.age_sent()
        self.b.process()                                        # not found -> re-send same coid
        self.assertEqual([p["coid"] for p in self.wb.placed], [self.wb.placed[0]["coid"]] * 2)
        self.b.process()
        self.assertEqual(self.order()["status"], "filled")
        self.assertEqual(len(self.positions()), 1)

    def test_timeout_response_lost_adopts_order(self):
        self.wb.timeout = "after"
        self.signal()
        self.wb.timeout = None
        self.age_sent()
        self.b.process()
        self.assertEqual(len(self.wb.placed), 1)                # never sent twice
        self.assertEqual(self.order()["status"], "filled")
        self.assertEqual(self.order()["broker_order_id"], "WB0001")

    def test_unconfirmable_order_gives_up_after_3_resends(self):
        self.wb.timeout = "lost"
        self.signal()
        for _ in range(4):
            self.age_sent()
            self.b.process()
        self.assertEqual(self.order()["status"], "expired")
        self.assertEqual(len(self.wb.placed), 4)

    def test_order_lookup_errors_give_up_and_reconcile(self):
        self.wb.fill = "none"
        self.signal()
        self.wb.order = lambda coid: (_ for _ in ()).throw(OrderRejected("PARAM_ERR", "bad request"))
        self.age_sent(2)
        self.b.process()
        self.assertEqual(self.order()["status"], "pending")      # keeps trying for a while
        self.age_sent(11)
        self.b.process()
        self.assertEqual(self.order()["status"], "expired")
        self.assertEqual(len(self.wb.placed), 1)                  # never re-sent blind

    def test_restart_does_not_double_send(self):
        self.wb.fill = "none"
        self.signal()
        b2 = WebullBroker(self.db, self.wb)                     # service restarted
        self.age_sent()
        b2.process()
        self.assertEqual(len(self.wb.placed), 1)
        b2.submit("form4", self.sid, "PED", "buy", "insider cluster")   # same signal again
        self.assertEqual(len(self.wb.placed), 1)
        self.assertEqual(len(self.db.q("SELECT * FROM orders WHERE side='buy'")), 1)

    def test_queued_until_market_open(self):
        self.open = False
        self.signal()
        self.assertEqual(self.order()["stage"], "queued")
        self.assertEqual(self.wb.placed, [])
        self.open = True
        self.b.process()
        self.assertEqual(len(self.wb.placed), 1)


class Rails(Base):
    def blocked(self, sym="PED"):
        self.signal(sym)
        o = self.order()
        self.assertEqual(o["status"], "skipped", o["note"])
        self.assertEqual(self.wb.placed, [])
        self.assertIn(o["symbol"], self.db.get("last_block"))
        return o["note"]

    def test_kill_file(self):
        open(config.KILL_FILE, "w").close()
        self.assertIn("kill file", self.blocked())

    def test_kill_file_still_allows_sells(self):
        self.signal()
        self.b.process()
        open(config.KILL_FILE, "w").close()
        self.b.manual_sell(self.positions()[0]["id"])
        self.assertEqual(self.wb.placed[-1]["side"], "sell")

    def test_max_open(self):
        config.MAX_OPEN = 1
        self.signal("PED")
        self.b.process()
        self.wb.placed.clear()
        self.assertIn("max 1 open", self.blocked("GME"))

    def test_max_buys_per_day(self):
        config.MAX_BUYS_PER_DAY = 2
        self.signal("PED")
        self.signal("GME")
        self.wb.placed.clear()
        self.yahoo["XYZ"] = 12.0
        self.quote("XYZ", 12.0)
        self.assertIn("buys/day", self.blocked("XYZ"))

    def test_max_buys_per_day_counts_dry_run(self):
        config.LIVE, config.MAX_BUYS_PER_DAY = False, 1
        self.signal("PED")
        self.signal("GME")
        self.assertIn("buys/day", self.order()["note"])

    def test_daily_loss_from_webull(self):
        self.wb.day_pnl = -50.01
        self.assertIn("daily loss", self.blocked())

    def test_daily_loss_from_local_positions(self):
        self.signal("PED")
        self.b.process()
        self.db.x("UPDATE positions SET last=entry-30/qty")     # pretend -$30 open
        self.db.x("INSERT INTO positions(username,src_pid,symbol,qty,entry,entry_ts,last,status,exit,exit_ts,pnl) "
                  "VALUES('form4',99,'OLD',1,50,?,30,'closed',30,?,-21)", (self.db.q("SELECT datetime('now') d")[0]["d"],
                                                                         datetime.now(timezone.utc).isoformat()))
        self.wb.placed.clear()
        self.assertIn("daily loss", self.blocked("GME"))

    def test_old_drawdown_does_not_count_as_today(self):
        self.signal("PED")
        self.b.process()
        self.db.x("UPDATE positions SET entry_ts='2026-01-02T15:00:00+00:00', last=entry-60/qty")  # -$60 since Jan
        self.wb.placed.clear()
        self.signal("GME")
        self.assertEqual(len(self.wb.placed), 1)                # Webull day P/L is 0 -> not blocked

    def test_price_drift(self):
        self.quote("PED", 10.4)                                 # 4% above Yahoo
        self.assertIn("price drift", self.blocked())

    def test_no_webull_quote(self):
        del self.wb.quotes["PED"]
        self.assertIn("no Webull quote", self.blocked())

    def test_settled_cash(self):
        self.wb.settled = 19.0
        self.assertIn("settled cash $19.00", self.blocked())

    def test_unsettled_cash_not_used(self):
        self.wb.settled, self.wb.unsettled = 5.0, 300.0         # proceeds of a sale today
        self.assertIn("settled cash", self.blocked())

    def test_exposure_cap(self):
        config.START_CASH = 30
        self.signal("PED")
        self.b.process()
        self.wb.placed.clear()
        self.assertIn("START_CASH", self.blocked("GME"))

    def test_webull_offline_balance(self):
        self.wb.balance = lambda: (_ for _ in ()).throw(WebullError("down"))
        self.assertIn("balance unavailable", self.blocked())

    def test_reconcile_mismatch_blocks_and_latches(self):
        self.signal("PED")
        self.b.process()
        self.wb.held["PED"]["qty"] += 1                         # someone bought in the app
        self.assertFalse(self.b.reconcile())
        self.assertEqual(self.db.get("reconcile_state"), "mismatch")
        self.assertIn("PED: Webull", self.db.get("reconcile_detail"))
        self.wb.placed.clear()
        self.assertIn("reconcile mismatch", self.blocked("GME"))
        self.wb.held["PED"]["qty"] -= 1                         # fixed by hand
        self.assertTrue(self.b.reconcile())                     # clean, but still latched
        self.assertEqual(self.db.get("reconcile_state"), "mismatch")
        self.assertTrue(self.b.reconcile(clear=True))           # `main.py reconcile`
        self.assertEqual(self.db.get("reconcile_state"), "ok")
        self.wb.placed.clear()
        self.signal("GME")
        self.assertEqual(len(self.wb.placed), 1)

    def test_reconcile_ignores_in_flight_orders(self):
        self.wb.fill = "partial"
        self.signal("PED")
        self.assertTrue(self.b.reconcile())                     # PED partially filled, order still working

    def test_reconcile_never_trades(self):
        self.wb.held["ZZZ"] = {"qty": 3, "cost": 5, "last": 5}
        self.b.reconcile()
        self.assertEqual(self.wb.placed, [])


class Exits(Base):
    def bought(self, sym="PED"):
        self.signal(sym)
        self.b.process()
        return self.positions()[0]

    def test_stop_sells_webull_quantity(self):
        p = self.bought()
        self.yahoo["PED"] = 8.4
        self.quote("PED", 8.4)
        self.b.mark()
        s = self.wb.placed[-1]
        self.assertEqual((s["side"], s["qty"]), ("sell", fmt_qty(p["qty"])))
        self.b.process()
        c = self.positions("closed")[0]
        self.assertAlmostEqual(c["exit"], round(8.4 * 0.999, 4))
        self.assertTrue(c["exit_reason"].startswith("stop"))
        self.assertLess(c["pnl"], 0)
        self.assertEqual(self.positions(), [])
        self.assertTrue(self.b.reconcile())

    def test_stop_ignores_bad_yahoo_print(self):
        self.bought()
        self.yahoo["PED"] = 8.0                                 # Yahoo says -20%, Webull says fine
        self.b.mark()
        self.assertEqual([p["side"] for p in self.wb.placed], ["buy"])

    def test_hold_expiry_sell_path(self):
        p = self.bought()
        self.b.submit("form4", p["src_pid"], "PED", "sell", "hold period")
        self.b.process()
        self.assertEqual(self.positions("closed")[0]["exit_reason"], "hold period")

    def test_partial_sell_keeps_rest_open(self):
        p = self.bought()
        self.wb.fill = "partial"
        self.b.manual_sell(p["id"])
        self.open = False
        self.b.process()
        self.b.process()
        self.assertAlmostEqual(self.positions()[0]["qty"], p["qty"] - round(p["qty"] / 2, 5), places=5)
        self.assertIn("partial", self.positions("closed")[0]["exit_reason"])

    def test_sell_rejected_stops_after_max_attempts(self):
        p = self.bought()
        self.wb.reject = "rejected"
        for _ in range(5):
            self.b.submit("form4", p["src_pid"], "PED", "sell", "hold period")
        sells = [x for x in self.wb.placed if x["side"] == "sell"]
        self.assertEqual(len(sells), config.MAX_SELL_ATTEMPTS)
        self.assertEqual(len({x["coid"] for x in sells}), len(sells))   # fresh id per attempt
        self.assertEqual(len(self.positions()), 1)

    def test_sell_refuses_when_webull_has_no_shares(self):
        p = self.bought()
        self.wb.held["PED"]["qty"] = 0
        self.b.manual_sell(p["id"])
        self.assertEqual([x["side"] for x in self.wb.placed], ["buy"])
        self.assertEqual(self.db.get("reconcile_state"), "mismatch")

    def test_sell_never_exceeds_bot_quantity(self):
        p = self.bought()
        self.wb.held["PED"]["qty"] += 5                         # extra shares that aren't the bot's
        self.b.manual_sell(p["id"])
        self.assertEqual(self.wb.placed[-1]["qty"], fmt_qty(p["qty"]))

    def test_manual_sell_message(self):
        p = self.bought()
        self.wb.fill = "none"
        r = self.b.manual_sell(p["id"])
        self.assertEqual(r["msg"], "PED sell sent to Webull")
        r = self.b.manual_sell(p["id"])
        self.assertIn("already working", r["msg"])


class Paper(unittest.TestCase):
    """PaperBroker unchanged: the paper control keeps behaving the same."""

    def test_paper_fill_and_stop(self):
        with tempfile.TemporaryDirectory() as d:
            mo, gp = prices.market_open, prices.get_price
            px = {"PED": 10.0}
            prices.market_open, prices.get_price = (lambda now=None: True), (lambda s: px.get(s))
            try:
                db = DB(os.path.join(d, "p.db"))
                b = PaperBroker(db)
                b.submit("form4", 1, "PED", "buy", "x")
                self.assertEqual(len(b.open_positions()), 1)
                px["PED"] = 8.0
                b.mark()
                self.assertEqual(len(b.open_positions()), 0)
                db.c.close()
            finally:
                prices.market_open, prices.get_price = mo, gp


if __name__ == "__main__":
    unittest.main()
