import sqlite3, statistics as st, config
c = sqlite3.connect(config.DB_PATH); c.row_factory = sqlite3.Row
rows = c.execute("""select s.id, s.ts, s.ticker, s.kind, p.entry, p.status, coalesce(p.exit, p.last) px,
    p.bench_entry be, p.bench_exit bx, p.exit_reason
  from signals s join positions p on p.username='form4' and p.src_pid=s.id where s.acted=1""").fetchall()
bl = c.execute("select v from kv where k='bench_last'").fetchone()
bl = float(bl[0]) if bl and bl[0] else None
out = []
for r in rows:
    buys = c.execute("""select owner, role, top_officer, sum(value) v, sum(value)/sum(shares) avgpx, count(distinct price) npx
      from insider_buys where ticker=? and txn_date>=date(?, '-8 day') and txn_date<=date(?) and plan=0
      group by owner having v>=?""", (r["ticker"], r["ts"][:10], r["ts"][:10], config.MIN_BUY_VALUE)).fetchall()
    ret = r["px"] / r["entry"] - 1
    b = (r["bx"] or (bl if r["status"] == "open" else None))
    vs = ret - (b / r["be"] - 1) if b and r["be"] else None
    tot = sum(x["v"] for x in buys) or 1
    ipx = sum(x["v"] * x["avgpx"] for x in buys) / tot if buys else None
    out.append(dict(t=r["ticker"], kind=r["kind"], ret=ret, vs=vs, n=len(buys), tot=tot,
        only10=bool(buys) and all(x["role"].strip() == "10% owner" for x in buys),
        any10=any("10% owner" in x["role"] for x in buys),
        vp=any(x["top_officer"] and "VICE" in x["role"].upper() for x in buys),
        oneprice=len(buys) >= 2 and len({round(x["avgpx"], 2) for x in buys}) == 1,
        chase=(r["entry"] / ipx - 1) if ipx else None, status=r["status"]))
def line(label, xs):
    if not xs: print(f"{label:<34} none"); return
    v = [x["vs"] for x in xs if x["vs"] is not None]
    print(f"{label:<34} n={len(xs):>3}  avg {st.fmean(x['ret'] for x in xs)*100:+6.2f}%  win {sum(x['ret']>0 for x in xs)/len(xs):>4.0%}"
          + (f"  vs {config.BENCH} {st.fmean(v)*100:+6.2f}%" if v else ""))
print(f"FORM 4 TRADES: {len(out)}  ({sum(x['status']=='open' for x in out)} open)   rules: cluster>={config.CLUSTER_MIN} in {config.CLUSTER_DAYS}d, "
      f"min ${config.MIN_BUY_VALUE:,.0f}, big buy ${config.BIG_BUY:,.0f}, hold {config.HOLD_DAYS}d, stop {config.STOP_LOSS_PCT:g}%")
line("all", out)
for k in sorted({x["kind"] for x in out}): line("kind: " + k, [x for x in out if x["kind"] == k])
line("cluster of 2", [x for x in out if x["kind"] == "cluster" and x["n"] == 2])
line("cluster of 3+", [x for x in out if x["kind"] == "cluster" and x["n"] >= 3])
line("only 10% owners buying", [x for x in out if x["only10"]])
line("includes a 10% owner", [x for x in out if x["any10"] and not x["only10"]])
line("officers/directors only", [x for x in out if not x["any10"]])
line("everyone paid the same price", [x for x in out if x["oneprice"]])
line("'top officer' was a VP", [x for x in out if x["vp"]])
line("total bought < $250k", [x for x in out if x["tot"] < 250e3])
line("total bought $250k-$1M", [x for x in out if 250e3 <= x["tot"] < 1e6])
line("total bought >= $1M", [x for x in out if x["tot"] >= 1e6])
ch = [x for x in out if x["chase"] is not None]
line("entry <= 5% above insiders' price", [x for x in ch if x["chase"] <= 0.05])
line("entry 5-15% above", [x for x in ch if 0.05 < x["chase"] <= 0.15])
line("entry > 15% above", [x for x in ch if x["chase"] > 0.15])
print("EXITS:", [tuple(r) for r in c.execute("select exit_reason, count(*), round(avg(exit/entry-1)*100,1) from positions where status='closed' and username='form4' group by 1")])
print("WORST:", [(x["t"], x["kind"], f"{x['ret']*100:+.0f}%") for x in sorted(out, key=lambda x: x["ret"])[:6]])
print("BEST: ", [(x["t"], x["kind"], f"{x['ret']*100:+.0f}%") for x in sorted(out, key=lambda x: -x["ret"])[:6]])
