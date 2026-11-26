"""SwingRank Crypto command line.

  python -m swingrank_crypto rank        score today's universe -> out/rank.json (+ table)
  python -m swingrank_crypto backtest    grade each factor and the total score on history
"""
import argparse, json, os, sys, time
from pathlib import Path
import numpy as np
import pandas as pd
import yaml

from . import data
from .factors import price_factors, DIRECTION
from .score import score

ROOT = Path(__file__).resolve().parent.parent


def load_cfg(path):
    return yaml.safe_load(open(path))


def panel(coins, refresh=True):
    btc = data.daily("BTC", refresh)
    frames = {}
    for c in coins:
        d1 = data.daily(c, refresh)
        if len(d1) < 40:
            print(f"  skip {c}: only {len(d1)} days of data", file=sys.stderr)
            continue
        frames[c] = price_factors(d1, btc, data.funding(c, refresh=refresh))
    return frames


def cmd_rank(cfg, args):
    coins = data.universe(cfg)
    frames = panel(coins)
    asof = min(f.index[-1] for f in frames.values())
    raw = pd.DataFrame({c: f.loc[:asof].iloc[-1] for c, f in frames.items()}).T
    # smart money: watched wallets' current positions
    wpath = Path(os.path.expanduser(cfg.get("wallets_from", "")))
    if wpath.is_file() and cfg["pillars"].get("smart_money"):
        addrs = [w["addr"] for w in json.loads(wpath.read_text()).get("wallets", [])]
        pos = data.wallet_positions(addrs)
        raw["wallets_net"] = [np.mean(pos[c]) if c in pos else np.nan for c in raw.index]
        raw["wallets_n"] = [len(pos.get(c, [])) for c in raw.index]
    s = score(raw, cfg)
    s["price"] = [data.daily(c, False)["c"].iloc[-1] for c in s.index]
    used = [f for facs in cfg["factors"].values() for f in facs if f in raw]
    res = s.join(raw[used].add_prefix("r_"))
    if "wallets_n" in raw:
        res = res.join(raw[["wallets_n"]])
    out = {"asof": asof.isoformat(), "generated": pd.Timestamp.now(tz="UTC").isoformat(),
           "n": len(s), "weights": cfg["pillars"],
           "coins": {c: {k: (None if pd.isna(v) else float(f"{float(v):.4g}") if k.startswith("r_") or k == "price" else round(float(v), 2))
                         for k, v in res.loc[c].items()}
                     for c in res.index}}
    dest = Path(args.out); dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp"); tmp.write_text(json.dumps(out, indent=1)); tmp.replace(dest)
    pd.set_option("display.width", 200)
    cols = ["rank", "score"] + list(cfg["pillars"])
    print(f"SwingRank Crypto as of {asof:%Y-%m-%d} — {len(s)} coins -> {dest}")
    print(s[cols].round(0).astype("Int64").to_string())


def spearman(a, b):
    m = a.notna() & b.notna()
    if m.sum() < 6:
        return np.nan
    return a[m].rank().corr(b[m].rank())


def cmd_backtest(cfg, args):
    coins = data.universe(cfg)
    frames = panel(coins, refresh=not args.no_refresh)
    target = args.target or cfg.get("grade_against", "fwd_7d")
    step = 7 if target == "fwd_7d" else 14          # non-overlapping dates -> honest t-stats
    allf = [f for facs in cfg["factors"].values() for f in facs if f != "wallets_net"]
    dates = sorted(set().union(*[f.index for f in frames.values()]))
    dates = [d for d in dates if d >= pd.Timestamp(args.start, tz="UTC")][::step]
    rows = []
    for d in dates:
        raw = pd.DataFrame({c: f.loc[d] for c, f in frames.items() if d in f.index}).T
        if len(raw) < 8 or raw[target].notna().sum() < 8:
            continue
        s = score(raw[allf], cfg)
        fwd = raw[target]
        r = {"date": d, "n": len(raw)}
        for f in allf:
            r[f] = spearman(raw[f] * DIRECTION.get(f, 1), fwd)
        for p in cfg["pillars"]:
            if p in s:
                r["P:" + p] = spearman(s[p], fwd)
        r["TOTAL"] = spearman(s["score"], fwd)
        top = s["score"].nlargest(5).index; bot = s["score"].nsmallest(5).index
        r["top5"] = fwd[top].mean(); r["bot5"] = fwd[bot].mean(); r["all"] = fwd.mean()
        rows.append(r)
    B = pd.DataFrame(rows).set_index("date")
    split = pd.Timestamp(args.split, tz="UTC")
    print(f"Graded on {target}, every {step} days (non-overlapping), universe {len(frames)} coins. "
          f"IC = rank correlation of factor with the next return; >0 means it worked.\n")
    for name, part in (("TRAIN", B[B.index < split]), ("HELD-OUT", B[B.index >= split])):
        if not len(part):
            continue
        print(f"== {name}: {part.index.min():%Y-%m-%d} .. {part.index.max():%Y-%m-%d}, {len(part)} dates, avg {part.n.mean():.0f} coins")
        cols = [c for c in B.columns if c not in ("n", "top5", "bot5", "all")]
        t = pd.DataFrame({"IC": part[cols].mean(), "t": part[cols].mean() / (part[cols].std() / np.sqrt(part[cols].count())),
                          "hit%": (part[cols] > 0).mean() * 100}).round(3)
        print(t.to_string())
        print(f"   top-5 avg {target}: {part.top5.mean()*100:+.2f}%   bottom-5: {part.bot5.mean()*100:+.2f}%   "
              f"all coins: {part['all'].mean()*100:+.2f}%   top beat all on {(part.top5 > part['all']).mean()*100:.0f}% of dates\n")
    (ROOT / "out").mkdir(exist_ok=True)
    B.to_csv(ROOT / "out" / f"backtest_{target}.csv")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="swingrank_crypto")
    ap.add_argument("--weights", default=str(ROOT / "weights" / "crypto.yaml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rank"); r.add_argument("--out", default=str(ROOT / "out" / "rank.json"))
    b = sub.add_parser("backtest")
    b.add_argument("--start", default="2024-06-01"); b.add_argument("--split", default="2026-01-01")
    b.add_argument("--target", choices=["fwd_7d", "fwd_14d"]); b.add_argument("--no-refresh", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_cfg(a.weights)
    {"rank": cmd_rank, "backtest": cmd_backtest}[a.cmd](cfg, a)


if __name__ == "__main__":
    main()
