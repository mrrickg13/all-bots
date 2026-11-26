"""Rewrite manual sells as if they never happened (eToro copies and Form 4 insider trades).

  python3 undo_manual.py            # dry run: shows what would change
  python3 undo_manual.py --apply    # writes it (stop the service first; back up the db)

eToro copies, for each position closed by 'manual sell':
  trader still holds it   -> reopened (cash returned to the position; repriced at next mark)
  trader has closed it    -> exit moved to when the bot saw the trader close, priced at that
                             hour's close (what the bot's copy would have sold at), reason
                             'trader closed'; cash adjusted by the difference
  can't price that time   -> left as is and listed

Form 4 trades (exit = HOLD_DAYS after entry):
  hold not over yet       -> reopened; the normal hold-period exit sells it on schedule
  hold already over       -> exit moved to the first market hour after the hold ended,
                             reason 'hold period'
"""
import sys
from datetime import datetime, timedelta, timezone

import config
import prices
from db import DB, now


def hold_exit_ts(entry_ts):
    """When the bot's hold-period exit would have filled: HOLD_DAYS after entry, at the next market hour."""
    t = datetime.fromisoformat(entry_ts) + timedelta(days=config.HOLD_DAYS)
    for _ in range(24 * 2 * 7):
        if prices.market_open(t):
            return t.isoformat(timespec="seconds")
        t += timedelta(minutes=30)
    return None


def plan_form4(p):
    end = hold_exit_ts(p["entry_ts"])
    if end is None or end > datetime.now(timezone.utc).isoformat():
        return ("reopen", p, None, None, None), -p["qty"] * p["exit"]
    px = prices.price_at(p["symbol"], end)
    if not px:
        return ("skip", p, end, None, "no price for the hold-end time"), 0.0
    return ("reprice", p, end, px, prices.price_at(config.BENCH, end)), p["qty"] * (px - p["exit"])


def main(apply):
    db = DB()
    rows = db.q("SELECT * FROM positions WHERE status='closed' AND exit_reason='manual sell' ORDER BY id")
    if not rows:
        print("no manual sells found")
        return 0
    cash_delta, plan = 0.0, []
    for p in rows:
        if p["username"] == "form4":
            step, d = plan_form4(p)
            plan.append(step)
            cash_delta += d
            continue
        held = db.q("SELECT 1 FROM seen WHERE username=? AND position_id=?", (p["username"], p["src_pid"]))
        if held:
            plan.append(("reopen", p, None, None, None))
            cash_delta -= p["qty"] * p["exit"]
            continue
        lot = db.q("SELECT closed_seen FROM lots WHERE username=? AND position_id=?", (p["username"], p["src_pid"]))
        ts = lot[0]["closed_seen"] if lot else None
        px = prices.price_at(p["symbol"], ts) if ts else None
        if not ts or not px or ts < p["exit_ts"]:
            plan.append(("skip", p, ts, px, "trader close time unknown" if not ts else
                         "no price for that time" if not px else "trader closed before your sell"))
            continue
        bench = prices.price_at(config.BENCH, ts)
        plan.append(("reprice", p, ts, px, bench))
        cash_delta += p["qty"] * (px - p["exit"])

    for kind, p, ts, px, extra in plan:
        sold = f"{p['symbol']:<6} {p['username'][:16]:<17} entry {p['entry']:.2f}  your sell {p['exit']:.2f}"
        if kind == "reopen":
            print(f"REOPEN   {sold}  ({'hold not over yet' if p['username'] == 'form4' else 'trader still holds'})")
        elif kind == "reprice":
            who = "hold ended" if p["username"] == "form4" else "trader closed"
            print(f"REPRICE  {sold}  -> {who} {ts[:16]} @ {px:.2f}  "
                  f"({(px / p['entry'] - 1) * 100:+.1f}% vs your {(p['exit'] / p['entry'] - 1) * 100:+.1f}%)")
            if abs(px / p["exit"] - 1) > 0.5:
                print("         ^ CHECK: price moved 50%+ between your sell and theirs (split / bad quote?)")
        else:
            print(f"SKIP     {sold}  ({extra})")
    print(f"\ncash change: {cash_delta:+.2f}   (current cash {float(db.get('cash')):.2f})")
    if not apply:
        print("dry run - nothing written. Re-run with --apply to make these changes.")
        return 0

    for kind, p, ts, px, bench in plan:
        if kind == "reopen":
            db.x("UPDATE positions SET status='open', last=exit, exit=NULL, exit_ts=NULL, exit_reason=NULL, "
                 "pnl=NULL, bench_exit=NULL WHERE id=?", (p["id"],))
        elif kind == "reprice":
            db.x("UPDATE positions SET exit=?, exit_ts=?, exit_reason=?, pnl=?, last=?, "
                 "bench_exit=COALESCE(?, bench_exit) WHERE id=?",
                 (px, ts, "hold period" if p["username"] == "form4" else "trader closed",
                  p["qty"] * (px - p["entry"]), px, bench, p["id"]))
        if kind != "skip":
            db.x("UPDATE orders SET status='undone', note='manual sell (undone)' WHERE id=(SELECT MAX(id) FROM orders "
                 "WHERE username=? AND src_pid=? AND side='sell' AND note='manual sell' AND status='filled')",
                 (p["username"], p["src_pid"]))
    db.set("cash", float(db.get("cash")) + cash_delta)
    n = sum(k != "skip" for k, *_ in plan)
    db.log(f"Manual sells undone: {n} rewritten, cash {cash_delta:+.2f}", "warn")
    print(f"applied: {n} positions rewritten; cash now {float(db.get('cash')):.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))
