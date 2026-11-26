"""Rewrite eToro manual sells as if they never happened.

  python3 undo_manual.py            # dry run: shows what would change
  python3 undo_manual.py --apply    # writes it (stop the service first; back up the db)

For each position closed by 'manual sell':
  trader still holds it   -> reopened (cash returned to the position; repriced at next mark)
  trader has closed it    -> exit moved to when the bot saw the trader close, priced at that
                             hour's close (what the bot's copy would have sold at), reason
                             'trader closed'; cash adjusted by the difference
  can't price that time   -> left as is and listed
"""
import sys

import config
import prices
from db import DB, now


def main(apply):
    db = DB()
    rows = db.q("SELECT * FROM positions WHERE status='closed' AND exit_reason='manual sell' "
                "AND username<>'form4' ORDER BY id")
    if not rows:
        print("no manual sells found")
        return 0
    cash_delta, plan = 0.0, []
    for p in rows:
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
            print(f"REOPEN   {sold}  (trader still holds)")
        elif kind == "reprice":
            print(f"REPRICE  {sold}  -> trader closed {ts[:16]} @ {px:.2f}  "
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
            db.x("UPDATE positions SET exit=?, exit_ts=?, exit_reason='trader closed', pnl=?, last=?, "
                 "bench_exit=COALESCE(?, bench_exit) WHERE id=?",
                 (px, ts, p["qty"] * (px - p["entry"]), px, bench, p["id"]))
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
