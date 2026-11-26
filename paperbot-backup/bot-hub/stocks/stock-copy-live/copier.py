"""Poll watched traders' live portfolios and turn opens/closes into paper orders."""
from concurrent.futures import ThreadPoolExecutor

import config
from broker import PaperBroker
from db import DB, now
from etoro import AuthError, EToro, OptedOut, is_us_equity


def traders_to_poll(db: DB):
    # active watchlist + anyone we still hold a copied position from
    rows = db.q("SELECT username FROM watchlist WHERE active=1 "
                "UNION SELECT DISTINCT username FROM positions WHERE status='open' AND username<>'form4'")
    return [r["username"] for r in rows]


def record_lots(db: DB, username, pos, inst):
    """Holding-time history: open time from eToro, close time = first poll the lot is gone."""
    t = now()
    known = {r["position_id"] for r in db.q("SELECT position_id FROM lots WHERE username=?", (username,))}
    for pid, p in pos.items():
        if pid in known:
            continue
        i = inst.get(p["instrumentId"]) or {}
        db.x("INSERT OR IGNORE INTO lots VALUES(?,?,?,?,?,?,?,?,?,NULL)",
             (username, pid, i.get("symbol"), int(is_us_equity(i)), int(bool(p.get("isBuy"))),
              p.get("leverage") or 1, p.get("investmentPct"), p.get("openTimestamp"), t))
    for r in db.q("SELECT position_id FROM lots WHERE username=? AND closed_seen IS NULL", (username,)):
        if r["position_id"] not in pos:
            db.x("UPDATE lots SET closed_seen=? WHERE username=? AND position_id=?", (t, username, r["position_id"]))


def poll_trader(db: DB, api: EToro, broker: PaperBroker, username, book=None):
    try:
        if book is None:
            book = api.live_portfolio(username)
    except OptedOut as e:
        db.log(f"{username}: portfolio unavailable ({e}); skipping", "warn")
        return
    pos = {p["positionId"]: p for p in (book.get("positions") or [])}
    inst = api.instruments([p["instrumentId"] for p in pos.values()])
    seen = {r["position_id"]: r for r in db.q("SELECT * FROM seen WHERE username=?", (username,))}
    if not pos and len(seen) > 5:
        # an empty book where we had many lots is almost always a bad response, not a full exit
        db.log(f"{username}: portfolio came back empty (had {len(seen)} lots) - ignoring this poll", "warn")
        return
    record_lots(db, username, pos, inst)
    baselined = db.get(f"baseline:{username}") is not None
    # size bar: a lot must be at least this trader's average position (capped at MIN_POS_PCT, floored)
    sizes = [q.get("investmentPct") or 0 for q in pos.values()]
    avg = sum(sizes) / len(sizes) if sizes else config.MIN_POS_PCT
    min_size = config.MIN_POS_PCT if config.SIZE_MODE == "fixed" else max(config.MIN_POS_FLOOR, min(config.MIN_POS_PCT, avg))
    active = bool(db.q("SELECT 1 FROM watchlist WHERE username=? AND active=1", (username,)))

    # new positions
    for pid, p in pos.items():
        if pid in seen:
            continue
        i = inst.get(p["instrumentId"]) or {}
        us = is_us_equity(i)
        db.x("INSERT OR IGNORE INTO seen VALUES(?,?,?,?,?,?,?)",
             (username, pid, p["instrumentId"], i.get("symbol"), int(bool(p.get("isBuy"))), int(us), now()))
        if not baselined or not active:
            continue  # first look at this trader: record, don't trade their existing book
        if not us:
            continue
        if not p.get("isBuy"):
            db.log(f"{username} shorted {i.get('symbol')} - shorts not copied")
            continue
        if (p.get("leverage") or 1) > config.MAX_LEVERAGE:
            db.log(f"{username} opened {i.get('symbol')} at x{p.get('leverage')} - over leverage cap, skipped")
            continue
        size = p.get("investmentPct") or 0
        if size < min_size:
            continue   # small top-up lot for this trader (not logged - too noisy)
        sym = i["symbol"]
        held = db.q("""SELECT (SELECT COUNT(*) FROM positions WHERE status='open' AND username=? AND symbol=?)
                            + (SELECT COUNT(*) FROM orders WHERE status='pending' AND side='buy'
                               AND username=? AND symbol=?) n""", (username, sym, username, sym))[0]["n"]
        if held >= config.MAX_PER_SYMBOL:
            db.log(f"{username} added to {sym} ({size:.1f}%) - already hold {held} copies, skipped")
            continue
        db.log(f"{username} opened {sym} ({size:.2f}% of book, bar {min_size:.2f}%) -> copying")
        broker.submit(username, pid, i["symbol"], "buy", f"{p.get('investmentPct', 0):.1f}% of book")

    # closed positions
    for pid, s in seen.items():
        if pid in pos:
            continue
        db.x("DELETE FROM seen WHERE username=? AND position_id=?", (username, pid))
        held = db.q("SELECT 1 FROM positions WHERE status='open' AND username=? AND src_pid=?", (username, pid))
        if held:
            db.log(f"{username} closed {s['symbol']} -> selling copy")
            broker.submit(username, pid, s["symbol"], "sell", "trader closed")

    if not baselined:
        db.set(f"baseline:{username}", now())
        db.log(f"{username}: baselined {len(pos)} existing positions (not copied)")


def _fetch(api, u):
    try:
        return u, api.live_portfolio(u), None
    except Exception as e:
        return u, None, e


def poll_all(db: DB, api: EToro, broker: PaperBroker):
    users = traders_to_poll(db)
    # network calls in parallel (eToro is slow per request); DB/broker work stays single-threaded
    with ThreadPoolExecutor(max_workers=max(1, config.POLL_WORKERS)) as ex:
        results = list(ex.map(lambda u: _fetch(api, u), users))
    for u, book, err in results:
        try:
            if err is not None:
                raise err
            poll_trader(db, api, broker, u, book)
        except OptedOut as e:
            db.log(f"{u}: portfolio unavailable ({e}); skipping", "warn")
        except AuthError:
            # eToro also answers 401 for some individual portfolios. Only treat it as a
            # key problem if a plain authenticated call fails too.
            api.check()   # raises AuthError if the keys really are bad
            db.log(f"{u}: portfolio returned 401 (restricted?) - skipping this trader", "warn")
        except Exception as e:
            db.log(f"{u}: poll error {e}", "error")
    broker.process()
    db.set("last_poll", now())
