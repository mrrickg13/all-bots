"""stock-copy: paper-trade eToro investors' US stock buys and SEC Form 4 insider buys.

  python3 main.py check           # test eToro keys
  python3 main.py sec-check       # test SEC EDGAR access (needs SEC_USER_AGENT)
  python3 main.py backfill [days] # load recent insider buys so clusters have history
  python3 main.py scout           # rebuild the eToro watchlist once
  python3 main.py run             # service loop + dashboard
  python3 main.py webull-check    # BROKER=webull: token approval, account, balance, positions, a quote
  python3 main.py reconcile       # BROKER=webull: compare Webull vs bot; clears a latched mismatch if clean
  python3 main.py seed PAPER_DB   # fresh live instance: copy the paper bot's Form 4 history
  python3 main.py compare PAPER_DB [days]   # live decisions vs paper for the same signals
"""
import sys
import time
from datetime import datetime, timezone

import config
from broker import make_broker
from copier import poll_all
from dashboard import serve
from db import DB, now
from etoro import AuthError, EToro
from form4 import FEED, Form4Source, SECError, parse_feed, sec_get
from scout import run_scout


def check(api):
    try:
        print(api.check())
        return 0
    except AuthError as e:
        print("eToro rejected the keys (401):", e)
        print("Check ETORO_API_KEY = Public Key, ETORO_USER_KEY = Private key (eyJ...), IP whitelist.")
        return 1


def sec_check():
    try:
        rows = parse_feed(sec_get(FEED.format(start=0)))
        print(f"SEC OK - {len(rows)} recent Form 4 filings in the feed")
        return 0
    except SECError as e:
        print("SEC:", e)
        return 1


def _hours_since(ts):
    if not ts:
        return 1e9
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 3600


def run(db, api, broker, f4):
    serve(db, broker)
    mode = "" if broker.kind == "paper" else (" LIVE" if config.LIVE else " DRY RUN")
    db.log(f"Started ({'MOCK' if config.MOCK else 'live data'}, broker {broker.kind}{mode}), "
           f"sources: {', '.join(config.SOURCES)}; dashboard on :{config.DASH_PORT}")
    nxt = {"etoro": 0.0, "form4": 0.0, "px": 0.0, "rec": 0.0}
    while True:
        t = time.time()
        try:
            # --- eToro traders
            if "etoro" in config.SOURCES and t >= nxt["etoro"]:
                try:
                    if _hours_since(db.get("last_scout")) >= config.SCOUT_HOURS:
                        run_scout(db, api)
                    poll_all(db, api, broker)
                    db.set("auth_error", "")
                    nxt["etoro"] = t + config.POLL_SECONDS
                except AuthError as e:
                    if not db.get("auth_error"):
                        db.log(f"eToro auth failed ({e}); retrying every 10 min - other sources keep running", "error")
                    db.set("auth_error", now())
                    nxt["etoro"] = t + 600
                except Exception as e:
                    db.log(f"eToro error: {e}", "error")
                    nxt["etoro"] = t + 120

            # --- SEC Form 4 insiders
            if "form4" in config.SOURCES and t >= nxt["form4"]:
                try:
                    f4.poll()
                    db.set("form4_error", "")
                    nxt["form4"] = t + config.FORM4_POLL_SECONDS
                except SECError as e:
                    if db.get("form4_error") != str(e):
                        db.log(f"Form 4 paused: {e}", "error")
                    db.set("form4_error", str(e))
                    nxt["form4"] = t + 600
                except Exception as e:
                    db.log(f"Form 4 error: {e}", "error")
                    nxt["form4"] = t + 120

            # --- fills, marks, stops
            if t >= nxt["px"]:
                broker.process()
                broker.mark()
                nxt["px"] = t + config.PRICE_SECONDS

            # --- Webull vs local positions
            if hasattr(broker, "reconcile") and t >= nxt["rec"]:
                broker.reconcile()
                nxt["rec"] = t + config.RECONCILE_MINUTES * 60
        except KeyboardInterrupt:
            return 0
        except Exception as e:
            db.log(f"loop error: {e}", "error")
        time.sleep(5)


def webull_check(broker):
    """Interactive first-run check. On the live account the first call waits for you to approve
    the API token in the Webull app (Menu > Messages > OpenAPI Notifications)."""
    if broker.kind != "webull":
        print("Set BROKER=webull in .env first")
        return 2
    print(f"Webull {config.WEBULL_ENV} - connecting (approve the token in the Webull app if asked)...")
    cl = broker.client
    if cl is None:
        print("FAILED:", broker.db.get("broker_error"))
        return 1
    from webull_client import WebullError
    try:
        print("accounts:", [{k: a.get(k) for k in ("account_id", "account_type", "account_class") if k in a}
                            for a in (cl.accounts() or [])])
        print("using account ...", str(cl.account_id)[-4:])
        b = cl.balance()
        print("balance:", {k: b[k] for k in ("settled_cash", "unsettled_cash", "buying_power", "net_liq")},
              "" if b["has_settled_field"] else "(WARNING: no settled_cash field in response)")
        print("positions:", {s: v["qty"] for s, v in cl.positions().items()} or "none")
        print("quote F:", cl.quote("F") or "none (market-data permission?)")
    except WebullError as e:
        print("FAILED:", e)
        return 1
    print("LIVE=1: orders WILL be sent" if config.LIVE else "LIVE=0: dry run, no orders will be sent")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "check":
        return check(EToro())
    if cmd == "sec-check":
        return sec_check()
    if cmd in ("seed", "compare"):
        if len(argv) < 3:
            print(f"usage: main.py {cmd} /home/ubuntu/bot-hub/stocks/stock-copy/data/stockcopy.db")
            return 2
        import paper_link
        if cmd == "seed":
            return paper_link.seed(DB(), argv[2])
        return paper_link.compare(DB(), argv[2], int(argv[3]) if len(argv) > 3 else 14)
    db, api = DB(), EToro()
    broker = make_broker(db)
    if cmd == "webull-check":
        return webull_check(broker)
    if cmd == "reconcile":
        if broker.kind != "webull":
            print("reconcile needs BROKER=webull")
            return 2
        ok = broker.reconcile(clear=True)
        print({"result": {True: "ok", False: "MISMATCH", None: "unknown"}[ok],
               "state": db.get("reconcile_state"), "detail": db.get("reconcile_detail") or ""})
        return 0 if ok else 1
    f4 = Form4Source(db, broker)
    if cmd == "scout":
        run_scout(db, api)
        return 0
    if cmd == "backfill":
        f4.backfill(int(argv[2]) if len(argv) > 2 else config.CLUSTER_DAYS)
        return 0
    if cmd == "run":
        return run(db, api, broker, f4)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
