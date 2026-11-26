"""Stage 1: prove the Webull plumbing in the SANDBOX before any real money.

  venv/bin/python webull_sandbox.py [SYMBOL]     # default F; run during market hours (9:30-16:00 ET)

Answers the open questions from the handoff and checks the assumptions WebullBroker relies on:
  1. connect + balance has settled_cash        4. limit order rests, then cancels cleanly
  2. Webull quote works (drift check needs it)  5. same client_order_id twice is refused (idempotency)
  3. $20 dollar-amount buy fills (fractional)   6. unknown client_order_id looks up as "not found"
  7. fractional market sell of what step 3 bought
Writes data/sandbox-report.json. Refuses to run unless WEBULL_ENV=sandbox.
"""
import json
import secrets
import sys
import time

import config
from webull_client import OrderRejected, WebullClient, WebullError

results = []


def check(name, fn):
    t = time.time()
    try:
        ok, info = fn()
    except (WebullError, OrderRejected) as e:
        ok, info = False, f"{type(e).__name__}: {e}"
    except Exception as e:
        ok, info = False, f"crash {type(e).__name__}: {e}"
    results.append({"check": name, "ok": ok, "info": info, "secs": round(time.time() - t, 1)})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {info}", flush=True)
    return ok


def wait_status(cl, coid, done=("FILLED", "CANCELLED", "FAILED"), secs=60):
    st = None
    for _ in range(secs // 2):
        st = cl.order(coid)
        if st and st["status"] in done:
            return st
        time.sleep(2)
    return st


def main():
    if config.WEBULL_ENV != "sandbox":
        print("Refusing: WEBULL_ENV must be 'sandbox' for this script.")
        return 2
    sym = (sys.argv[1] if len(sys.argv) > 1 else "F").upper()
    run = "sbx" + secrets.token_hex(3)
    cl = WebullClient()
    state = {}

    def bal():
        b = cl.balance()
        state["bal"] = b
        return b["has_settled_field"], {k: b[k] for k in ("settled_cash", "unsettled_cash", "buying_power", "net_liq")}
    check("1 balance has settled_cash", bal)

    def quote():
        q = cl.quote(sym)
        state["q"] = q
        return bool(q), q or "no quote - set REQUIRE_BROKER_QUOTE=0 or get market-data permission"
    check(f"2 quote {sym}", quote)

    def amount_buy():
        coid = f"{run}-amt"
        oid = cl.place(coid, sym, "buy", amount=20)
        st = wait_status(cl, coid)
        state["amt"] = st
        ok = bool(st and st["status"] == "FILLED")
        frac = st and abs(st["filled_qty"] - round(st["filled_qty"])) > 1e-9
        return ok, f"order {oid} -> {st}; fractional qty: {bool(frac)}"
    amount_ok = check("3 $20 dollar-amount buy (SIZING=amount works?)", amount_buy)

    def limit_cancel():
        px = (state.get("q") or {}).get("price") or 10
        coid = f"{run}-lim"
        state["lim_coid"] = coid
        cl.place(coid, sym, "buy", qty=1, limit_price=round(px * 0.5, 2))
        st = wait_status(cl, coid, done=("SUBMITTED", "PENDING", "FILLED", "FAILED"), secs=20)
        if not st or st["status"] not in ("SUBMITTED", "PENDING"):
            return False, f"expected resting order, got {st}"
        cl.cancel(coid)
        st = wait_status(cl, coid, done=("CANCELLED",), secs=30)
        return bool(st and st["status"] == "CANCELLED"), f"rested then {st and st['status']}"
    check("4 limit buy rests + cancel", limit_cancel)

    def dup():
        try:
            cl.place(state.get("lim_coid", f"{run}-lim"), sym, "buy", qty=1, limit_price=1.00)
        except OrderRejected as e:
            text = f"{e.code} {e.msg}".lower()
            known = any(w in text for w in ("duplicate", "already exist", "repeat"))
            return True, f"refused ({e}){'' if known else ' - NOTE: update the duplicate-text match in broker._send'}"
        return False, "Webull ACCEPTED a reused client_order_id - restart safety depends on this; do not go live"
    check("5 reused client_order_id refused", dup)

    def missing():
        st = cl.order(f"{run}-nope")
        return st is None, f"lookup returned {st!r}"
    check("6 unknown client_order_id -> not found", missing)

    def sell():
        held = cl.positions().get(sym)
        if not held:
            return False, "no position to sell (step 3 didn't fill?)"
        coid = f"{run}-s1"
        cl.place(coid, sym, "sell", qty=held["qty_str"])
        st = wait_status(cl, coid)
        return bool(st and st["status"] == "FILLED"), f"sold {held['qty_str']} -> {st}"
    if amount_ok:
        check("7 fractional market sell", sell)

    passed = all(r["ok"] for r in results)
    rec = "amount" if amount_ok else "shares"
    report = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "symbol": sym, "passed": passed,
              "recommended_SIZING": rec, "results": results}
    path = config.BASE / "data" / "sandbox-report.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(report, indent=2, default=str))
    print(f"\n{'ALL PASS' if passed else 'SOME CHECKS FAILED'} - set SIZING={rec} in .env. Report: {path}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
