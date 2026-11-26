"""CLI:
  python -m swingrank run [--demo] [--limit N]   fetch data and save today's snapshot
  python -m swingrank top [-n 25] [--sector X]   print the ranking with current weights
  python -m swingrank explain TICKER             factor-by-factor breakdown
  python -m swingrank check                      validate the weights file
  python -m swingrank serve [--port 8090]        start the dashboard
"""
from __future__ import annotations

import argparse
import logging
import sys

import pandas as pd


def _fmt(v, pct=False):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    if pct:
        return f"{v:.0%}"
    return f"{v:,.3g}" if abs(v) < 1000 else f"{v:,.0f}"


def _load_dotenv() -> None:
    """Load KEY=VALUE lines from the project's .env so manual runs see the same keys
    as the systemd services. Existing environment variables win."""
    import os
    from .config import ROOT
    f = ROOT / ".env"
    if not f.exists():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip("'\"")
            if v:
                os.environ.setdefault(k.strip(), v)


def _print_survivorship(out: dict) -> None:
    cv = out["coverage"]
    print(f"survivorship check {out['window'][0]} → {out['window'][1]} "
          f"(S&P 500 membership known through {cv['membership_through']})")
    print(f"  former S&P 500 members in the window: {cv['former_members']}  ·  found on Yahoo: "
          f"{cv['former_found_on_yahoo']}  ·  no data: {len(cv['former_no_data'])}")
    print(f"  member-days with price data: {cv['share_with_data']:.1%}")
    if cv["former_no_data"]:
        print("  no data (acquired / delisted / renamed): " + ", ".join(cv["former_no_data"][:40])
              + (" …" if len(cv["former_no_data"]) > 40 else ""))
    us = out["universes"]
    print("\n20 days after each setup, vs that universe's own average stock (n / excess / t):")
    head = "  " + f"{'setup':<58}" + "".join(f"{k:>24}" for k in us)
    print(head)
    for s in out["setups"]:
        cells = []
        for k in us:
            e = us[k]["events"].get(s["key"]) or {}
            d, t, n = e.get("d20"), e.get("t20"), e.get("n") or 0
            cells.append(f"{n:>5} {('—' if d is None else format(d, '+.2%')):>8} {('—' if t is None else format(t, '+.1f')):>6}  ")
        print(f"  {s['label'][:58]:<58}" + "".join(f"{c:>24}" for c in cells))
    print("\n  universe return over the window: " + "  ".join(
        f"{k} {us[k]['ew_return']:+.1%}" for k in us))
    if out.get("bias_20d"):
        print("\nhow much today's-members list flatters each setup (S&P 500, survivors minus point-in-time, 20d):")
        for k, v in out["bias_20d"].items():
            print(f"  {k:<18} {v:+.2%}")


def _print_research(out: dict) -> None:
    e = out.get("era") or {}
    print(f"research as of {out['asof']}  price-only days: {(e.get('price_only') or {}).get('days', 0)}  "
          f"live days: {(e.get('live') or {}).get('days', 0)}")
    mk = out.get("market") or {}
    if mk.get("by_state"):
        print(f"\nmarket direction (O'Neil M) — now: {(mk.get('current') or {}).get('text', '?')}")
        print("  next 20 days, by state:            days   SPY      avg stock  hit   t")
        for r in mk["by_state"]:
            f_ = lambda x: "—" if x is None else f"{x:+.2%}"
            hit = "—" if r["ew_hit"] is None else f"{r['ew_hit']:.0%}"
            t = "—" if r["t"] is None else f"{r['t']:+.1f}"
            print(f"  {r['label']:<32} {r['days']:>5}  {f_(r['spy_20d']):>7}  {f_(r['ew_20d']):>8}  {hit:>4}  {t}")
        ftd = mk.get("follow_through_days") or []
        if ftd:
            print("  follow-through days: " + ", ".join(
                f"{x['date']} (SPY {'—' if x['spy_20d'] is None else format(x['spy_20d'], '+.1%')} 20d)" for x in ftd[-8:]))
    u = (e.get("universe") or {})
    if u:
        print(f"universe: {u.get('label')}")
    for r in out.get("robustness") or []:
        if not r.get("mean") and r.get("mean") != 0:
            continue
        pc = lambda x: "—" if x is None else f"{x:+.2%}"
        tt = lambda x: "—" if x is None else f"{x:+.1f}"
        bm, xb = r["busiest_month"], r["ex_busiest"]
        print(f"\nrobustness — {r['label']} (20d vs the average stock)")
        print(f"  all {r['n']} events: {pc(r['mean'])}  t {tt(r['t_naive'])} counted per event, "
              f"t {tt(r['t_weekly'])} per week ({r['weeks']} weeks)")
        print(f"  calm market:   n {r['calm']['n']:>5}  {pc(r['calm']['mean'])}  t/wk {tt(r['calm']['t_weekly'])}")
        print(f"  market stress: n {r['stress']['n']:>5}  {pc(r['stress']['mean'])}  t/wk {tt(r['stress']['t_weekly'])}"
              f"   (SPY 10%+ off its high)")
        print(f"  busiest month {bm['month']}: {bm['n']} events ({bm['share']:.0%}), {pc(bm['mean'])}  ·  "
              f"without it: {pc(xb['mean'])}  t/wk {tt(xb['t_weekly'])}")
        print(f"  quarters positive: {r['quarters_positive']}   "
              + "  ".join(f"{q['q']} {pc(q['mean'])}({q['n']})" for q in r["by_quarter"]))
    print("\npaper portfolios (total / vs SPY / vs equal-weight / max DD / trades / win):")
    for s in sorted(out["strategies"], key=lambda s: -((s["stats"] or {}).get("total_return") or -9)):
        st = s["stats"] or {}
        tr, sp, ew = st.get("total_return"), st.get("spy_return"), st.get("ew_return")
        f = lambda x: "—" if x is None else f"{x:+.1%}"
        if not st.get("trades"):
            print(f"  {s['label']:<36} no trades (needs data this history doesn't have)")
            continue
        print(f"  {s['label']:<36} {f(tr):>8} {f(None if tr is None or sp is None else tr - sp):>8} "
              f"{f(None if tr is None or ew is None else tr - ew):>8} "
              f"{f(st.get('max_drawdown')):>8} {st.get('trades', 0):>6} "
              f"{'—' if st.get('win_rate') is None else format(st['win_rate'], '.0%'):>5}")
    print("\ntiming vs the average stock (peak day / avg at peak / avg at day 20 with t-stat / suggested stop):")
    for ev in out["events"]:
        if ev.get("peak_day"):
            stop = f"-{ev['suggested_stop']:.1%}" if ev.get("suggested_stop") else "—"
            d20 = "—" if ev.get("d20") is None else f"{ev['d20']:+.2%}"
            t20 = "" if ev.get("t20") is None else f" t {ev['t20']:+.1f}"
            print(f"  {ev['label'][:58]:<58} day {ev['peak_day']:>2} {ev['peak_excess']:+.2%}  "
                  f"20d {d20}{t20:<8} stop {stop}  (n={ev['n']})")
    print("\nwhat predicts 20-day excess returns (IC, t-stat; |t| >= 2 is meaningful):")
    rows = [r for r in out["ic"] if (r.get("h20") or {}).get("n_days")]
    for r in sorted(rows, key=lambda r: -(r["h20"].get("ic") or 0)):
        h = r["h20"]
        t = "" if h.get("t") is None else f"t {h['t']:+.1f}"
        print(f"  {r['name']:<26} {h['ic']:+.3f}  {t:<8} top-bottom {('—' if h.get('spread') is None else format(h['spread'], '+.1%'))}")
    for fl in (out.get("suggestions") or {}).get("flags", []):
        print(f"  ! {fl}")
    print("\nfull detail: dashboard → Research")


def _print_lab(out: dict) -> None:
    f = lambda x: "—" if x is None else f"{x:+.1%}"
    p = out["periods"]
    print(f"lab: {out['n_combos']} combos · chosen on {p['in_sample'][0]}→{p['in_sample'][1]}, "
          f"checked on {p['out_of_sample'][0]}→{p['out_of_sample'][1]} (unseen)")
    bm = out.get("benchmarks") or {}
    for k, v in bm.items():
        print(f"  {k.replace('_', ' ')}: SPY {f(v.get('spy'))}, equal-weight universe {f(v.get('ew'))}")
    print("  'excess' below = return minus the equal-weight universe (fair for equal-weight portfolios)")
    for title, key in (("ENTRY", "by_entry"), ("EXIT", "by_exit"), ("MARKET FILTER", "by_regime")):
        print(f"\n{(title + ' (median across all combos)'):<46} in-sample   held-out  held-out DD")
        for k, v in sorted(out[key].items(), key=lambda kv: -(kv[1]["oos_excess"] if kv[1]["oos_excess"] is not None else -9)):
            if v.get("no_data"):
                print(f"  {v['label'][:44]:<44} no trades — needs earnings/insider history (backfill-events)")
                continue
            print(f"  {v['label'][:44]:<44} {f(v['is_excess']):>9}  {f(v['oos_excess']):>9}   {f(v['oos_dd']):>8}")
    print("\nTOP 12 by in-sample risk-adjusted excess; ✓ = still beat the average stock on held-out data")
    print(f"  {'':2}{'rule':<64} {'IS exc':>8} {'OOS exc':>8} {'OOS DD':>8} {'trades':>6} {'win':>5}")
    for c in out["top"]:
        o, i = c.get("oos") or {}, c.get("is") or {}
        mark = "✓" if c["id"] in out["holds_up"] else " "
        win = "—" if o.get("win") is None else f"{o['win']:.0%}"
        print(f"  {mark} {c['label'][:64]:<64} {f(i.get('excess')):>8} {f(o.get('excess')):>8} "
              f"{f(o.get('max_dd')):>8} {o.get('trades', 0):>6} {win:>5}")
    if out.get("yaml"):
        print("\nTo paper-trade the survivors nightly, paste into weights/strategies.yaml under strategies:\n")
        print(out["yaml"])


def main(argv=None) -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(prog="swingrank")
    ap.add_argument("--weights", help="weights YAML (default weights/swing.yaml)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--demo", action="store_true", help="use synthetic data")
    r.add_argument("--limit", type=int, help="only the first N tickers (testing)")
    t = sub.add_parser("top")
    t.add_argument("-n", type=int, default=25)
    t.add_argument("--sector")
    t.add_argument("--min-signals", type=int, default=0, help="only tickers with at least N confluence signals")
    t.add_argument("--need", default="", help="signal letters that must all be present, e.g. XI")
    t.add_argument("--canslim", type=int, metavar="N", help="only tickers passing at least N of the 7 CAN SLIM checks")
    t.add_argument("--breakouts", action="store_true", help="only tickers at a CAN SLIM buy point today")
    e = sub.add_parser("explain")
    e.add_argument("ticker")
    sub.add_parser("check")
    sub.add_parser("coverage", help="how much data each factor has in the latest snapshot")
    sub.add_parser("congress", help="sync congressional trades now and show the most-bought tickers")
    bf = sub.add_parser("backfill", help="one-time: download ~2y of daily bars and rebuild price-only history")
    bf.add_argument("--years", type=float, default=2.0)
    bf.add_argument("--limit", type=int)
    bf.add_argument("--from-db", action="store_true", help="rebuild from saved bars, no download")
    be = sub.add_parser("backfill-events", help="one-time: ~2y of earnings surprises (Yahoo) + insider trades (OpenInsider)")
    be.add_argument("--years", type=float, default=2.0)
    be.add_argument("--check", action="store_true", help="fetch a small sample and show it, nothing saved")
    be.add_argument("--skip-earnings", action="store_true")
    be.add_argument("--skip-insider", action="store_true")
    be.add_argument("--skip-analyst", action="store_true", help="earnings only, no analyst upgrades/downgrades")
    rp = sub.add_parser("research", help="grade factors, timing studies, paper portfolios -> data/research.json")
    rp.add_argument("--universe", choices=["all", "pit500", "sp500"],
                    help="research universe (default: universe.research in the weights file)")
    sub.add_parser("notify", help="send tonight's summary to ntfy")
    lb = sub.add_parser("lab", help="test entry x exit x market-filter combos with walk-forward validation")
    lb.add_argument("--entries", help="comma list, e.g. canslim,base_breakout,oversold (default: all)")
    lb.add_argument("--exits", help="comma list, e.g. oneil,trail15 (default: all)")
    lb.add_argument("--regimes", help="comma list, e.g. always,mrule (default: all)")
    lb.add_argument("--list", action="store_true", help="show the available entries / exits / regimes")
    lb.add_argument("--universe", choices=["all", "pit500", "sp500"])
    fs = sub.add_parser("form4-study", help="backtest: do SwingRank scores help pick Form 4 insider buys?")
    fs.add_argument("--events", default="~/bot-hub/stocks/stock-copy/data/events.csv",
                    help="stock-copy signal_study.py --csv output (default: ~/bot-hub/stocks/stock-copy/data/events.csv)")
    fs.add_argument("--horizon", type=int, default=21, choices=[5, 10, 21, 42], help="hold, trading days")
    fs.add_argument("--groups", choices=["traded", "all"], default="traded",
                    help="traded = cluster + big buy (what the bot trades); all adds single $50k+ buys")
    fs.add_argument("--universe", choices=["all", "pit500", "sp500"], default="all",
                    help="default all: the ~1,500 stocks the live ranking covers")
    fs.add_argument("--csv", action="store_true", help="also write data/form4_study_events.csv")
    up = sub.add_parser("upswing", help="does the score come BEFORE a +10%-before--7% run? live grade / history test")
    up.add_argument("mode", choices=["live", "history"])
    up.add_argument("--every", type=int, default=5, help="history: test every Nth trading day")
    up.add_argument("--holdout", type=float, default=0.4, help="history: share of latest dates held out")
    up.add_argument("--universe", choices=["pit500", "all", "sp500"])
    up.add_argument("--date", help="live: one run date, stock by stock (e.g. 2026-10-23)")
    up.add_argument("--top", type=int, default=50, help="live --date: how many of the top to list")
    up.add_argument("--as-shown", action="store_true",
                    help="live: grade the rankings saved each night instead of re-scoring with today's weights")
    sub.add_parser("nightly", help="run + research + notify (what the timer calls)")
    xe = sub.add_parser("expect", help="pre-earnings expectations: data + news/StockTwits/Reddit/X chatter")
    xe.add_argument("tickers", nargs="*", help="any tickers (default: everything reporting soon)")
    xe.add_argument("--upcoming", action="store_true", help="every stock reporting within SWINGRANK_EXPECT_DAYS")
    xe.add_argument("--grade", action="store_true", help="score past expectations against what happened")
    xe.add_argument("--posts", type=int, default=8, help="beat/miss posts to show per ticker")
    kn = sub.add_parser("knives", help="split oversold events: which keep falling, which bounce")
    kn.add_argument("--universe", choices=["all", "pit500", "sp500"])
    cb = sub.add_parser("combos", help="test stacked signals (pairs / triples) with walk-forward validation")
    cb.add_argument("--max-size", type=int, default=3)
    cb.add_argument("--min-n", type=int, default=40, help="minimum in-sample events for a combination")
    cb.add_argument("--universe", choices=["all", "pit500", "sp500"])
    tr = sub.add_parser("trace", help="work backwards from a move: what fired before these stocks ran")
    tr.add_argument("tickers", nargs="+")
    tr.add_argument("--days", type=int, default=22, help="window to look for the run in (trading days)")
    tr.add_argument("--no-ranks", action="store_true", help="skip rank history (faster)")
    sv = sub.add_parser("survivorship", help="re-test key setups on point-in-time S&P 500 members vs today's survivors")
    sv.add_argument("--years", type=float, default=2.0)
    sv.add_argument("--refresh", action="store_true", help="re-download membership history and former members' bars")
    xp = sub.add_parser("x", help="X accounts: 'check' handles or 'sync' posts now")
    xp.add_argument("action", choices=["check", "sync"])
    s = sub.add_parser("serve")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8090)
    a = ap.parse_args(argv)

    import warnings
    warnings.filterwarnings("ignore", module="yfinance")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("yfinance", "urllib3", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if a.cmd == "run":
        from .pipeline import run
        asof = run(demo=a.demo, limit=a.limit, weights=a.weights)
        print(f"snapshot saved for {asof}")
        try:
            from . import upswing
            upswing.save_ranking(asof, weights=a.weights)
        except Exception as e:
            logging.getLogger("swingrank").warning("saving the ranking failed: %s", e)
        return 0

    if a.cmd == "backfill":
        from . import backfill
        n = backfill.run(years=a.years, limit=a.limit, from_db=a.from_db)
        print(f"price-only history: {n} trading days. Next: python -m swingrank research")
        return 0

    if a.cmd == "backfill-events":
        from datetime import date, timedelta
        from . import storage
        from .config import db_path
        from .providers import events
        con = storage.connect(db_path())
        events.ensure(con)
        if a.check:
            end = date.today()
            df = events.fetch_insider_range(end - timedelta(days=7), end, "P")
            print(f"OpenInsider purchases filed in the last 7 days: {len(df)} rows (all pages)")
            print(df.head(5).to_string(index=False) if len(df) else "  (none — the date-range query may need fixing)")
            e, an = events.fetch_yahoo_events(["AAPL", "NVDA"], limit=6, workers=1)
            print(f"\nYahoo earnings rows for AAPL+NVDA (blank actual = scheduled): {len(e)}")
            print(e.to_string(index=False) if len(e) else "  (none — earnings dates unavailable)")
            print(f"\nYahoo analyst actions for AAPL+NVDA: {len(an)} rows, since {an.date.min() if len(an) else '—'}")
            if len(an):
                print(an.sort_values("date").tail(8)[["ticker", "date", "firm", "action", "to_grade",
                                                       "pt_prior", "pt_current", "score"]].to_string(index=False))
            return 0
        dates = storage.run_dates(con)
        if not dates:
            print("run `python -m swingrank run` first (need the ticker list)")
            return 1
        _, meta = storage.load_snapshot(con, dates[0])
        tickers = sorted(meta.index)
        end = date.today()
        start = end - timedelta(days=int(365.25 * a.years) + 31)
        if not a.skip_insider:
            n = events.backfill_insider(con, start, end)
            print(f"insider: saved {n} filings {start} → {end}")
        if not a.skip_earnings:
            lim = int(a.years * 4) + 16              # + 2 extra years for EPS growth/acceleration, + scheduled dates
            e, an = events.fetch_yahoo_events(tickers, limit=lim, analyst=not a.skip_analyst)
            n = events.save_earnings(con, e)
            print(f"earnings: saved {n} reports/scheduled dates for {len(tickers)} tickers")
            if not a.skip_analyst:
                n = events.save_analyst(con, an)
                print(f"analyst actions: saved {n} rows (since {an.date.min() if len(an) else '—'})")
        print("next: python -m swingrank research && python -m swingrank lab")
        return 0

    if a.cmd == "form4-study":
        import os
        from . import form4study
        _, text = form4study.run(os.path.expanduser(a.events), horizon=a.horizon, groups=a.groups,
                                 universe=a.universe, weights=a.weights, csv=a.csv)
        print(text)
        return 0

    if a.cmd == "research":
        from . import research
        out = research.run(weights=a.weights, universe=a.universe)
        _print_research(out)
        return 0

    if a.cmd == "expect":
        from datetime import date
        from . import expect, storage
        from .config import db_path
        from .providers import events
        con = storage.connect(db_path())
        expect.ensure(con)
        events.ensure(con)
        if a.grade:
            expect.print_grade(expect.grade(con))
            con.close()
            return 0
        asof = date.today().isoformat()
        names = {}
        dates = storage.run_dates(con)
        if dates:
            raw, meta = storage.load_snapshot(con, dates[0])
            names = meta["name"].dropna().to_dict()
        tickers = [t.upper().replace(".", "-") for t in a.tickers]
        if a.upcoming or not tickers:
            if not dates:
                print("no snapshot yet — run `python -m swingrank run` first, or name tickers")
                return 1
            dte = raw.get("days_to_earnings", pd.Series(dtype=float)).dropna()
            tickers = dte[(dte >= 0) & (dte <= expect.EXPECT_DAYS)].sort_values().index[:expect.MAX_TICKERS].tolist()
            print(f"{len(tickers)} stocks report within {expect.EXPECT_DAYS} business days")
        else:
            missing = [t for t in tickers if not expect.next_earnings(con, t, asof)]
            if missing:                                   # tickers outside the universe: fetch their calendar now
                e, an = events.fetch_yahoo_events(missing, limit=12, analyst=True, workers=1)
                events.save_earnings(con, e)
                events.save_analyst(con, an)
            for t in tickers:
                if t not in names:
                    try:
                        from .providers.yahoo import _yf
                        names[t] = (_yf().Ticker(t).info or {}).get("shortName")
                    except Exception:
                        pass
        rows: list = []
        expect.run_for(con, tickers, names, asof, keep=rows)
        con.close()
        order = {t: i for i, t in enumerate(tickers)}
        expect.print_report(sorted(rows, key=lambda r: order.get(r["ticker"], 0)), show_posts=a.posts)
        return 0

    if a.cmd == "knives":
        from . import knives
        knives.print_report(knives.run(weights=a.weights, universe=a.universe))
        return 0

    if a.cmd == "combos":
        from . import combos
        combos.print_report(combos.run(weights=a.weights, universe=a.universe, max_size=a.max_size, min_n=a.min_n))
        return 0

    if a.cmd == "trace":
        from . import trace
        trace.print_report(trace.run(a.tickers, days=a.days, weights=a.weights, with_ranks=not a.no_ranks))
        return 0

    if a.cmd == "survivorship":
        from . import survivorship
        _print_survivorship(survivorship.run(years=a.years, refresh=a.refresh))
        return 0

    if a.cmd == "lab":
        from . import lab
        if a.list:
            for name, tbl in (("entries", lab.ENTRIES), ("exits", lab.EXITS), ("regimes", lab.REGIMES)):
                print(f"{name}:")
                for k, v in tbl.items():
                    print(f"  {k:<22} {v[0]}")
            return 0
        _print_lab(lab.run(weights=a.weights, entries=a.entries, exits=a.exits, regimes=a.regimes, universe=a.universe))
        return 0

    if a.cmd == "notify":
        from . import notify
        notify.run(weights=a.weights)
        return 0

    if a.cmd == "upswing":
        from . import upswing
        if a.mode == "live" and a.date:
            upswing.print_date(upswing.date_report(a.date, top=a.top, weights=a.weights, as_shown=a.as_shown))
            return 0
        if a.mode == "live":
            rep = upswing.live(weights=a.weights, as_shown=a.as_shown)
            upswing.print_live(rep)
        else:
            rep = upswing.history(weights=a.weights, every=a.every, holdout=a.holdout, universe=a.universe)
            upswing.print_history(rep)
        print(f"\nsaved {rep['_path']}")
        return 0

    if a.cmd == "nightly":
        from . import notify, research
        from .pipeline import run
        asof = run(weights=a.weights)
        print(f"snapshot saved for {asof}")
        try:
            from . import upswing
            print(f"ranking saved: {upswing.save_ranking(asof, weights=a.weights)} stocks")
        except Exception as e:
            logging.getLogger("swingrank").warning("saving the ranking failed: %s", e)
        rs = None
        try:
            rs = research.run(weights=a.weights)
            _print_research(rs)
        except Exception as e:
            logging.getLogger("swingrank").warning("research step failed: %s", e)
        try:
            from . import expect, storage
            from .config import db_path
            con = storage.connect(db_path())
            expect.grade(con)                    # refresh the pre-earnings scorecard
            con.close()
        except Exception as e:
            logging.getLogger("swingrank").warning("expect grade failed: %s", e)
        try:
            from . import upswing
            upswing.live(weights=a.weights)      # refresh data/upswing_live.json
        except BaseException as e:               # SystemExit too: never let the grade stop notify
            logging.getLogger("swingrank").warning("upswing grade failed: %s", e)
        try:
            notify.run(weights=a.weights)
        except Exception as e:
            logging.getLogger("swingrank").warning("notify step failed: %s", e)
        return 0

    if a.cmd == "check":
        from .config import load_profile, weights_path
        cfg = load_profile(a.weights)
        print(f"OK: {a.weights or weights_path()} — {len(cfg['pillars'])} pillars, "
              f"{sum(len(v or {}) for v in cfg['factors'].values())} factors")
        return 0

    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("swingrank.web:app", host=a.host, port=a.port)
        return 0

    if a.cmd == "congress":
        from datetime import date
        from . import storage
        from .config import db_path, load_profile
        from .factors import compute_congress_factors
        from .providers import congress
        key = congress.api_key()
        if not key:
            print("DISCLOSED_CAPITOL_API_KEY is not set — add it to ~/swingrank-hub/swingrank/.env")
            return 1
        con = storage.connect(db_path())
        try:
            n = congress.sync(con, key)
        except RuntimeError as e:
            print(f"congress sync failed: {e}")
            return 1
        total = con.execute("SELECT COUNT(*), MIN(disclosure_date), MAX(disclosure_date) "
                            "FROM congress_trades").fetchone()
        print(f"synced {n} rows; stored {total[0]} trades disclosed {total[1]} to {total[2]}")
        today = date.today().isoformat()
        tr = congress.load(con, today)
        f = compute_congress_factors(tr, sorted(tr.ticker.dropna().unique()),
                                     load_profile(a.weights).get("congress_leaders"))
        f = f.sort_values("congress_net_buyers_30d", ascending=False)
        print("\nmost net-bought by Congress (disclosed last 30 days):")
        for tk, r in f.head(15).iterrows():
            print(f"  {tk:<7} net buyers {int(r.congress_net_buyers_30d):+d}   "
                  f"net ${r.congress_net_buy_usd_30d:,.0f}")
        return 0

    if a.cmd == "x":
        from datetime import date
        from . import storage
        from .config import db_path
        from .factors import compute_x_factors
        from .providers import xposts
        tok = xposts.token()
        if not tok:
            print("X_BEARER_TOKEN is not set — add it to ~/swingrank-hub/swingrank/.env")
            return 1
        con = storage.connect(db_path())
        handles = xposts.load_handles()
        if a.action == "check":
            accts, missing = xposts.resolve(con, xposts._session(tok), handles)
            print(f"{len(accts)} of {len(handles)} handles found on X:\n")
            for _, r in accts.sort_values("followers", ascending=False).iterrows():
                bio = " ".join(str(r.description or "").split())[:70]
                print(f"  @{r.username:<16} {str(r['name'])[:24]:<24} {int(r.followers or 0):>9,}  {bio}")
            if missing:
                print(f"\nNOT FOUND (fix in weights/x_accounts.yaml): {', '.join('@' + m for m in missing)}")
            print("\nConfirm each name/bio is the right person; edit x_accounts.yaml if not.")
            print("To re-check a changed handle, it is looked up fresh automatically.")
            return 0
        st = xposts.sync(con, tok, handles)
        print(f"read {st['posts_read']} posts from {st['accounts']} accounts "
              f"(~${st['posts_read'] * 0.005:.2f})")
        m = xposts.load_mentions(con, date.today().isoformat())
        f = compute_x_factors(m, sorted(m.ticker.dropna().unique())).sort_values(
            "elite_mentions_7d", ascending=False)
        print("\nmost-mentioned by tracked traders (last 7 days):")
        for tk, r in f.head(20).iterrows():
            who = ", ".join(sorted(m[m.ticker == tk].author.unique()))
            print(f"  ${tk:<6} {int(r.elite_mentions_7d)} traders   {who}")
        return 0

    if a.cmd == "coverage":
        from . import storage
        from .config import db_path
        from .factors import REGISTRY
        con = storage.connect(db_path())
        dates = storage.run_dates(con)
        if not dates:
            print("no snapshots yet")
            return 1
        raw, meta = storage.load_snapshot(con, dates[0])
        info = storage.run_info(con, dates[0])
        n = len(meta)
        print(f"as of {dates[0]}: {n} tickers  (notes: {info.get('notes') or 'none'})")
        print(f"  {'sector known':<32}{meta.sector.notna().sum():>6}  {meta.sector.notna().mean():>5.0%}")
        for f in sorted(REGISTRY, key=lambda f: (REGISTRY[f].source, f)):
            have = int(raw[f].notna().sum()) if f in raw else 0
            print(f"  {f:<32}{have:>6}  {have / n if n else 0:>5.0%}   {REGISTRY[f].source}")
        return 0

    from .ranking import rank
    table, contrib, cfg, info = rank(weights=a.weights)

    if a.cmd == "top":
        tb = table[table["rank"].notna()]
        if a.sector:
            tb = tb[tb.sector.str.lower() == a.sector.lower()]
        if a.min_signals:
            tb = tb[tb.signals >= a.min_signals]
        for letter in a.need.upper():
            tb = tb[tb.badges.str.contains(letter, regex=False)]
        from . import canslim, market
        mk = market.latest()
        cs = {t: canslim.summary(r, mk)[0] for t, r in tb.iterrows()}
        if a.canslim:
            tb = tb[[cs[t] >= a.canslim for t in tb.index]]
        if a.breakouts:
            tb = tb[[canslim.breakout_today(r) for _, r in tb.iterrows()]]
        if mk:
            print(f"market: {mk['text']}")
        pillars = [c for c in tb.columns if c.startswith("pillar_")]
        print(f"as of {info.get('asof')}  ({int(table['rank'].notna().sum())} ranked)")
        hdr = f"{'#':>4} {'ticker':<7}{'score':>6}{'Δ':>5} {'sig':<6}{'earn':>5} {'CS':>3} " + " ".join(f"{p[7:11]:>5}" for p in pillars)
        print(hdr)
        for tk, row in tb.head(a.n).iterrows():
            d = row["rank_chg"]
            d = "" if pd.isna(d) or d == 0 else f"{int(d):+d}"
            de = row.get("days_to_earnings")
            de = f"E{int(de)}" if de is not None and pd.notna(de) and de <= 10 else ""
            print(f"{int(row['rank']):>4} {tk:<7}{row.total:>6.1f}{d:>5} {row.badges:<6}{de:>5} {cs[tk]:>3} " +
                  " ".join(f"{row[p]:>5.0f}" if pd.notna(row[p]) else "    —" for p in pillars))
        return 0

    if a.cmd == "explain":
        tk = a.ticker.upper()
        if tk not in table.index:
            print(f"{tk} not in latest snapshot", file=sys.stderr)
            return 1
        row = table.loc[tk]
        rk = "unranked" if pd.isna(row["rank"]) else f"#{int(row['rank'])}"
        print(f"{tk}  {row.get('name') or ''}  [{row.get('sector') or '?'}]")
        print(f"score {row.total:.1f}  {rk}  coverage {row.coverage:.0%}  as of {info.get('asof')}  "
              f"signals: {row.badges or 'none'}")
        from . import canslim, market
        mk = market.latest()
        print(f"market: {mk['text'] if mk else 'unknown (no SPY bars yet)'}")
        print("CAN SLIM: " + canslim.text(row, mk) + ("   ← at a buy point today" if canslim.breakout_today(row) else ""))
        de, an = row.get("days_to_earnings"), row.get("analyst_net_30d")
        print(f"next earnings: {'unknown' if de is None or pd.isna(de) else f'in {int(de)} business days'}"
              + ("  ⚠ reports soon — expect a gap" if de is not None and pd.notna(de) and de <= 10 else "")
              + f"   analysts (30d, up − down): {'—' if an is None or pd.isna(an) else f'{int(an):+d}'}\n")
        c = contrib[contrib.ticker == tk].copy()
        c = c.reindex(c.contribution.abs().sort_values(ascending=False).index)
        print(f"{'pillar':<12}{'factor':<22}{'raw':>10}{'score':>7}{'weight':>8}{'contrib':>9}")
        for _, x in c.iterrows():
            print(f"{x.pillar:<12}{x.factor:<22}{_fmt(x.raw):>10}"
                  f"{_fmt(x.score):>7}{_fmt(x.eff_weight, pct=True):>8}{x.contribution:>+9.1f}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
