"""stock-copy: paper-trade eToro investors' US stock buys and SEC Form 4 insider buys.

  python3 main.py check           # test eToro keys
  python3 main.py sec-check       # test SEC EDGAR access (needs SEC_USER_AGENT)
  python3 main.py backfill [days] # load recent insider buys so clusters have history
  python3 main.py scout           # rebuild the eToro watchlist once
  python3 main.py sr-tag          # tag untagged positions with their SwingRank bucket
  python3 main.py trader-gains    # each trader's own return since start vs your copies
  python3 main.py run             # service loop + dashboard
"""
import sys
import time
from datetime import datetime, timezone

import config
from broker import PaperBroker
from copier import poll_all
from dashboard import serve
from db import DB, now
from etoro import AuthError, EToro
from form4 import FEED, Form4Source, SECError, parse_feed, sec_get
from scout import run_scout
import srtag
import tradergain
from watchdog import alive, ready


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


def trader_gains(db, api):
    from dashboard import state
    n = tradergain.refresh(db, api, force=True)
    s = state(db)
    st = s["trader_start"]
    print(f"refreshed {n} traders. Window: after {st} close -> now.  {config.BENCH} same window: "
          + ("-" if s["bench_since"] is None else f"{s['bench_since'] * 100:+.1f}%"))
    print(f"{'trader':<20}{'their acct':>11}{'copies avg':>11}{'copies $ret':>12}{'n':>4}  read")
    for r in s["by_trader"]:
        if r["username"] == "form4":
            continue
        a, c, cd = r.get("acct"), r["ret"], r.get("ret_dollar")
        f = lambda x: "      -" if x is None else f"{x * 100:+7.1f}%"
        read = ""
        if a is not None and cd is not None:
            read = ("both flat/down -> time" if a < 0.01 and cd < 0.01 else
                    "copies lag their account" if a - cd > 0.02 else
                    "copies keeping up" if cd >= a - 0.02 else "")
        print(f"{r['username'][:19]:<20}{f(a):>11}{f(c):>11}{f(cd):>12}{r['n']:>4}  {read}")
    return 0


def sr_tag(db):
    if not srtag.enabled():
        print("SWINGRANK_URL is not set in .env - nothing to do")
        return 1
    total = 0
    while True:
        n = srtag.retry(db, limit=200)
        total += n
        if n < 200:
            break
    left = db.q("SELECT COUNT(*) n FROM positions WHERE sr_bucket IS NULL")[0]["n"]
    counts = db.q("SELECT COALESCE(sr_bucket,'untagged') b, COUNT(*) n FROM positions GROUP BY 1 ORDER BY 2 DESC")
    print(f"tagged {total} now; by bucket: " + ", ".join(f"{r['b']} {r['n']}" for r in counts))
    if left:
        print(f"{left} still untagged - SwingRank unreachable? {db.get('sr_error') or ''}")
        print(f"check: curl -s {config.SWINGRANK_URL.rstrip('/')}/api/score/AAPL")
        return 1
    return 0


def _hours_since(ts):
    if not ts:
        return 1e9
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 3600


def run(db, api, broker, f4):
    serve(db, broker)
    db.log(f"Started ({'MOCK' if config.MOCK else 'live data'}), sources: {', '.join(config.SOURCES)}; "
           f"dashboard on :{config.DASH_PORT}")
    nxt = {"etoro": 0.0, "form4": 0.0, "px": 0.0, "sr": 0.0}
    ready()
    while True:
        alive()
        db.set("heartbeat", now())
        t = time.time()
        try:
            # --- eToro traders
            if "etoro" in config.SOURCES and t >= nxt["etoro"]:
                try:
                    if _hours_since(db.get("last_scout")) >= config.SCOUT_HOURS:
                        run_scout(db, api)
                    poll_all(db, api, broker)
                    db.set("auth_error", "")
                    try:
                        tradergain.refresh(db, api)       # every 6h; one call per trader
                    except AuthError:
                        raise
                    except Exception as e:
                        db.log(f"Trader gains error: {e}", "warn")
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
                broker.backfill_bench()
                nxt["px"] = t + config.PRICE_SECONDS

            # --- SwingRank shadow tags that missed (SwingRank was down / older positions)
            if t >= nxt["sr"]:
                try:
                    srtag.retry(db, limit=25)
                except Exception as e:
                    db.log(f"SwingRank retry error: {e}", "warn")
                nxt["sr"] = t + 600
        except KeyboardInterrupt:
            return 0
        except Exception as e:
            db.log(f"loop error: {e}", "error")
        time.sleep(5)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "check":
        return check(EToro())
    if cmd == "sec-check":
        return sec_check()
    db, api = DB(), EToro()
    broker = PaperBroker(db)
    f4 = Form4Source(db, broker)
    if cmd == "scout":
        run_scout(db, api)
        return 0
    if cmd == "backfill":
        f4.backfill(int(argv[2]) if len(argv) > 2 else config.CLUSTER_DAYS)
        return 0
    if cmd == "trader-gains":
        return trader_gains(db, api)
    if cmd == "sr-tag":
        return sr_tag(db)
    if cmd == "run":
        return run(db, api, broker, f4)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
