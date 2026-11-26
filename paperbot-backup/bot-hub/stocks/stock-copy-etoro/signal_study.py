"""How do stocks move after the insider buys this bot trades on?  (event study)

Downloads SEC's quarterly Form 3/4/5 data sets (one ~8 MB zip per quarter), rebuilds the
bot's signals from them with the CURRENT .env rules, pulls daily prices from Yahoo, and
reports returns at several holding periods - raw, vs SPY, and with the bot's stop loss.

  python3 signal_study.py                       # last 6 quarters, current .env rules
  python3 signal_study.py --quarters 2025q1,2025q2,2025q3,2025q4,2026q1,2026q2,2026q3
  python3 signal_study.py --csv events.csv      # one row per event with every horizon

Entry = the OPEN of the first trading day after the filing date (filings mostly land after
the close, so this is what the bot could realistically get). Horizons are trading days.
Downloads are cached in data/form345/ and data/prices/, so re-runs are fast.
"""
import argparse
import csv
import io
import json
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import config
from form4 import TOP_TITLES, TickerMap, clean_ticker

DATA = Path(config.DB_PATH).parent
F345 = DATA / "form345"
PRICES = DATA / "prices"
URLS = ["https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/{q}_form345.zip",
        "https://www.sec.gov/files/datastandardsinnovation/data/insider-transactions-data-sets/{q}_form345.zip"]
HORIZONS = [1, 3, 5, 10, 21, 42, 63]   # trading days (21 ~ 1 month, 63 ~ 3 months)
_last = [0.0]


# ---------------------------------------------------------------- downloads
def fetch(url, ua, pause):
    wait = pause - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise


def default_quarters(n=6):
    d = date.today()
    y, q = d.year, (d.month - 1) // 3 + 1
    out = []
    for _ in range(n):
        q -= 1
        if q == 0:
            y, q = y - 1, 4
        out.append(f"{y}q{q}")
    return list(reversed(out))


def load_quarter(q):
    F345.mkdir(parents=True, exist_ok=True)
    path = F345 / f"{q}_form345.zip"
    if not path.exists():
        if "@" not in config.SEC_USER_AGENT:
            raise SystemExit("Set SEC_USER_AGENT in .env (name + email) - SEC requires it.")
        for u in URLS:
            blob = fetch(u.format(q=q), config.SEC_USER_AGENT, 0.5)
            if blob and blob[:2] == b"PK":
                path.write_bytes(blob)
                break
        else:
            print(f"  {q}: not published (or not reachable) - skipped")
            return None
    return zipfile.ZipFile(path)


def tsv(zf, name):
    member = next(m for m in zf.namelist() if m.upper().endswith(name))
    with zf.open(member) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", errors="replace"),
                                  delimiter="\t", quoting=csv.QUOTE_NONE)


def pdate(s):
    s = (s or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def num(s):
    try:
        return float((s or "").replace(",", ""))
    except ValueError:
        return None


# ---------------------------------------------------------------- insider purchases
def purchases(quarters, tickers):
    rows = []
    for q in quarters:
        zf = load_quarter(q)
        if not zf:
            continue
        subs = {}
        for r in tsv(zf, "SUBMISSION.TSV"):
            if (r.get("DOCUMENT_TYPE") or r.get("FORM_TYPE") or "").strip() != "4":
                continue
            plan = (r.get("AFF10B5ONE") or "").strip().lower() in ("1", "true", "y", "yes")
            subs[r["ACCESSION_NUMBER"]] = (pdate(r.get("FILING_DATE")), (r.get("ISSUERCIK") or "").lstrip("0"),
                                           r.get("ISSUERNAME", ""), r.get("ISSUERTRADINGSYMBOL", ""), plan)
        owners = {}
        for r in tsv(zf, "REPORTINGOWNER.TSV"):
            acc = r["ACCESSION_NUMBER"]
            if acc in subs and acc not in owners:   # first owner, like the live bot
                rel = (r.get("RPTOWNER_RELATIONSHIP") or "").upper()
                title = r.get("RPTOWNER_TITLE") or ""
                owners[acc] = (r.get("RPTOWNERNAME", "?"), rel, title,
                               "OFFICER" in rel and bool(TOP_TITLES.search(title)))
        n = 0
        for r in tsv(zf, "NONDERIV_TRANS.TSV"):
            acc = r["ACCESSION_NUMBER"]
            if acc not in subs or (r.get("TRANS_CODE") or "").strip() != "P":
                continue
            if (r.get("TRANS_ACQUIRED_DISP_CD") or "").strip() != "A":
                continue
            filed, cik, issuer, sym, plan = subs[acc]
            tdate, sh, px = pdate(r.get("TRANS_DATE")), num(r.get("TRANS_SHARES")), num(r.get("TRANS_PRICEPERSHARE"))
            if plan or not filed or not tdate or not sh or not px or px < config.MIN_PRICE:
                continue
            if (filed - tdate).days > config.MAX_TXN_AGE_DAYS:
                continue
            t, ex = tickers.resolve(cik, clean_ticker(sym))
            if (ex == "OTC" and config.SKIP_OTC) or not clean_ticker(t):
                continue
            name, rel, title, top = owners.get(acc, ("?", "", "", False))
            rows.append({"acc": acc, "filed": filed, "txn": tdate, "ticker": clean_ticker(t), "issuer": issuer,
                         "owner": name, "top": top, "value": sh * px})
            n += 1
        print(f"  {q}: {n} open-market purchases kept")
    return rows


def build_events(rows):
    """Replay the bot's rules day by day: cluster / big buy, with cooldown. Also a
    comparison group of single large buys that the current rules do NOT trade."""
    by_ticker = {}
    for r in rows:
        by_ticker.setdefault(r["ticker"], []).append(r)
    events = []
    for t, rs in by_ticker.items():
        last_signal = None
        for d in sorted({r["filed"] for r in rs}):
            win = [r for r in rs if r["filed"] <= d and r["txn"] >= d - timedelta(days=config.CLUSTER_DAYS)]
            per = {}
            for r in win:
                o = per.setdefault(r["owner"], {"v": 0.0, "top": False})
                o["v"] += r["value"]
                o["top"] |= r["top"]
            big_owners = [o for o in per.values() if o["v"] >= config.MIN_BUY_VALUE]
            kind = None
            if len(big_owners) >= config.CLUSTER_MIN:
                kind = "cluster"
            elif any(o["top"] and o["v"] >= config.BIG_BUY for o in per.values()):
                kind = "big buy"
            today_max = max((r["value"] for r in rs if r["filed"] == d), default=0)
            if kind and (last_signal is None or (d - last_signal).days >= config.COOLDOWN_DAYS):
                events.append({"ticker": t, "filed": d, "group": kind, "value": sum(o["v"] for o in per.values())})
                last_signal = d
            elif not kind and today_max >= 50000:
                events.append({"ticker": t, "filed": d, "group": "single $50k+ (not traded)", "value": today_max})
    return events


# ---------------------------------------------------------------- prices
def history(sym, start, end):
    PRICES.mkdir(parents=True, exist_ok=True)
    path = PRICES / f"{sym}.json"
    if path.exists() and time.time() - path.stat().st_mtime < 86400:
        js = json.loads(path.read_text())
    else:
        p1 = int(datetime(start.year, start.month, 1, tzinfo=timezone.utc).timestamp()) - 40 * 86400
        p2 = int(time.time())
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym.replace('.', '-'))}"
               f"?period1={p1}&period2={p2}&interval=1d&events=split")
        try:
            raw = fetch(url, "Mozilla/5.0", 0.3)
            js = json.loads(raw) if raw else {}
        except Exception:
            js = {}
        path.write_text(json.dumps(js))
    try:
        res = js["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose") or q["close"]
    except (KeyError, IndexError, TypeError):
        return []
    bars = []
    for i, ts in enumerate(res.get("timestamp") or []):
        o, c, lo, a = q["open"][i], q["close"][i], q["low"][i], adj[i]
        if None in (o, c, lo, a) or min(o, c, lo, a) <= 0:   # Yahoo sometimes sends 0 for a missing open/low
            continue
        f = a / c   # split/dividend adjust every field the same way
        bars.append((datetime.fromtimestamp(ts, timezone.utc).date(), o * f, c * f, lo * f))
    return bars


def returns(bars, filed, spy):
    i = next((k for k, b in enumerate(bars) if b[0] > filed), None)
    if i is None:
        return None
    d0, entry = bars[i][0], bars[i][1]
    spy_i = next((k for k, b in enumerate(spy) if b[0] >= d0), None)
    out = {"entry_date": d0}
    stop = entry * (1 - config.STOP_LOSS_PCT / 100)
    stopped = None
    for h in range(1, max(HORIZONS) + 1):
        k = i + h - 1
        if k >= len(bars):
            break
        b = bars[k]
        if stopped is None and b[3] <= stop:
            stopped = min(stop, b[1]) / entry - 1   # gap below the stop fills at the open
        if h in HORIZONS:
            out[h] = b[2] / entry - 1
            out[f"s{h}"] = stopped if stopped is not None else out[h]
            if spy_i is not None and spy_i + h - 1 < len(spy):
                out[f"x{h}"] = out[h] - (spy[spy_i + h - 1][2] / spy[spy_i][1] - 1)
    return out


# ---------------------------------------------------------------- report
def pct(x):
    return "    -  " if x is None else f"{x * 100:+6.2f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quarters", help="comma list like 2025q4,2026q1 (default: last 6)")
    ap.add_argument("--csv", help="write one row per event")
    a = ap.parse_args()
    quarters = a.quarters.split(",") if a.quarters else default_quarters()
    print(f"Quarters: {', '.join(quarters)}")
    print(f"Rules: cluster {config.CLUSTER_MIN}+ insiders >= ${config.MIN_BUY_VALUE:,.0f} within {config.CLUSTER_DAYS}d, "
          f"big buy >= ${config.BIG_BUY:,.0f}, cooldown {config.COOLDOWN_DAYS}d, stop {config.STOP_LOSS_PCT:g}%, "
          f"OTC {'skipped' if config.SKIP_OTC else 'included'}")

    rows = purchases(quarters, TickerMap())
    events = build_events(rows)
    print(f"{len(rows)} purchases -> {len(events)} events. Fetching prices for "
          f"{len({e['ticker'] for e in events})} tickers (cached after the first run)...")
    start = min((e["filed"] for e in events), default=date.today())
    spy = history("SPY", start, date.today())
    if not spy:
        raise SystemExit("Could not get SPY prices from Yahoo - check the Pi's internet access.")
    done = 0
    for e in events:
        e.update(returns(history(e["ticker"], start, date.today()), e["filed"], spy) or {})
        done += 1
        if done % 100 == 0:
            print(f"  prices {done}/{len(events)}", flush=True)
    events = [e for e in events if "entry_date" in e]

    groups = ["cluster", "big buy", "single $50k+ (not traded)"]
    traded = [e for e in events if e["group"] in ("cluster", "big buy")]
    print(f"\n{len(events)} events with prices ({len(traded)} that the bot's rules would trade)\n")
    for label, evs in [("BOT SIGNALS (cluster + big buy)", traded)] + [(g.upper(), [e for e in events if e["group"] == g]) for g in groups]:
        if not evs:
            continue
        if sum(1 for e in evs if 1 in e) < 5:
            print(f"{label}: only {len(evs)} events - too few to summarise\n")
            continue
        print(f"{label}")
        print(f"  {'hold':>8} {'n':>5} {'mean':>8} {'median':>8} {'win%':>6} {'vs SPY':>8} {'w/ stop':>8}")
        for h in HORIZONS:
            xs = [e[h] for e in evs if h in e]
            if len(xs) < 5:
                continue
            ex = [e[f"x{h}"] for e in evs if f"x{h}" in e]
            st = [e[f"s{h}"] for e in evs if f"s{h}" in e]
            print(f"  {str(h) + 'd':>8} {len(xs):>5} {pct(statistics.fmean(xs))} {pct(statistics.median(xs))} "
                  f"{sum(x > 0 for x in xs) / len(xs):>6.0%} {pct(statistics.fmean(ex) if ex else None)} "
                  f"{pct(statistics.fmean(st))}")
        print()
    print("hold = trading days after entry (21 ~ 1 month, which is close to the bot's 30-calendar-day exit).")
    print("vs SPY = average return minus SPY's return over the same days. w/ stop = with the bot's stop loss.")
    print("Small n = noisy. This is a historical study, not a promise about future trades.")

    if a.csv:
        cols = ["ticker", "group", "filed", "entry_date", "value"] + [str(h) for h in HORIZONS] + \
               [f"x{h}" for h in HORIZONS] + [f"s{h}" for h in HORIZONS]
        with open(a.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for e in events:
                w.writerow([e.get(c if not c.isdigit() else int(c), "") for c in cols])
        print(f"\nWrote {len(events)} events to {a.csv}")


if __name__ == "__main__":
    main()
