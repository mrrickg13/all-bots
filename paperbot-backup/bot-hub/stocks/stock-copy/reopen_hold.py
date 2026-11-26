"""Undo Form 4 'hold period' exits: put those copies back as open positions.

  python3 reopen_hold.py            # dry run: shows what would change
  python3 reopen_hold.py --apply    # writes it (stop the service first)

Each copy closed by the 30-day timer is reopened at its old exit price (repriced at the next mark)
and its sale proceeds come back out of cash - as if the timer had never fired. From then on it
exits when an insider behind the signal sells. If one of them has ALREADY reported a sale,
the bot sells it again on its next Form 4 poll.
"""
import sys

from db import DB


def main(apply):
    db = DB()
    rows = db.q("SELECT * FROM positions WHERE status='closed' AND username='form4' "
                "AND exit_reason='hold period' ORDER BY id")
    if not rows:
        print("no 'hold period' exits found")
        return 0
    cash = float(db.get("cash"))
    proceeds = sum(p["qty"] * p["exit"] for p in rows)
    for p in rows:
        print(f"REOPEN  {p['symbol']:<7} entry {p['entry']:.2f} ({p['entry_ts'][:10]})  "
              f"sold {p['exit']:.2f} ({p['exit_ts'][:10]})  {(p['exit'] / p['entry'] - 1) * 100:+.1f}%")
    print(f"\ncash {cash:.2f} -> {cash - proceeds:.2f}")
    if cash - proceeds < 0:
        print("note: cash goes negative until other copies close (paper account only)")
    if not apply:
        print("dry run - nothing written. Re-run with --apply.")
        return 0
    for p in rows:
        db.x("UPDATE positions SET status='open', last=exit, exit=NULL, exit_ts=NULL, exit_reason=NULL, "
             "pnl=NULL, bench_exit=NULL WHERE id=?", (p["id"],))
        db.x("UPDATE orders SET status='undone', note='hold period (undone)' WHERE id=(SELECT MAX(id) FROM orders "
             "WHERE username='form4' AND src_pid=? AND side='sell' AND note='hold period' AND status='filled')",
             (p["src_pid"],))
    db.set("cash", cash - proceeds)
    db.log(f"Hold-period exits undone: {len(rows)} reopened, cash {-proceeds:+.2f}", "warn")
    print(f"applied: {len(rows)} reopened")
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))
