"""SEC Form 4 insider-buy source.

Polls EDGAR's live Form 4 feed, parses each filing, records open-market purchases
(transaction code P), and turns two kinds of event into paper buys:
  * cluster  - CLUSTER_MIN+ different insiders buy the same stock within CLUSTER_DAYS
  * big buy  - one CEO/CFO/President/Chair buys >= BIG_BUY
Positions exit when one of the insiders behind the signal reports selling the stock (Form 4 code S),
or after HOLD_DAYS if that is set above 0 (a backstop), or on the broker's stop loss if set.
"""
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import config
from broker import PaperBroker
from db import DB, now
from watchdog import alive

FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&company=&dateb="
        "&owner=include&start={start}&count=100&output=atom")
DAILY_INDEX = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/form.{d}.idx"
ARCHIVES = "https://www.sec.gov/Archives/"
ATOM = "{http://www.w3.org/2005/Atom}"
SOURCE = "form4"
TOP_TITLES = re.compile(r"\b(CEO|CFO|CHIEF EXECUTIVE|CHIEF FINANCIAL|PRESIDENT|CHAIR)", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS form4_seen (acc TEXT PRIMARY KEY, ts TEXT);
CREATE TABLE IF NOT EXISTS insider_buys (
  id INTEGER PRIMARY KEY, acc TEXT, filed TEXT, ticker TEXT, issuer TEXT, owner TEXT,
  role TEXT, top_officer INT, txn_date TEXT, shares REAL, price REAL, value REAL, plan INT,
  UNIQUE(acc, owner, txn_date, price, shares));
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY, ts TEXT, ticker TEXT, kind TEXT, detail TEXT, acted INT, note TEXT);
CREATE TABLE IF NOT EXISTS insider_sells (
  id INTEGER PRIMARY KEY, acc TEXT, filed TEXT, ticker TEXT, owner TEXT, txn_date TEXT,
  shares REAL, price REAL, value REAL, plan INT, UNIQUE(acc, owner, txn_date, price, shares));
CREATE TABLE IF NOT EXISTS signal_owners (sid INT, owner TEXT, PRIMARY KEY (sid, owner));
"""


class SECError(Exception):
    pass


# ---------------------------------------------------------------- HTTP
_last = [0.0]


def sec_get(url, retries=4):
    if not config.SEC_USER_AGENT or "@" not in config.SEC_USER_AGENT:
        raise SECError("Set SEC_USER_AGENT in .env, e.g. 'stock-copy you@example.com' (SEC requires it)")
    for attempt in range(retries):
        wait = 0.35 - (time.time() - _last[0])   # ~3 req/s, well under SEC's 10 req/s
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": config.SEC_USER_AGENT,
                                                   "Accept-Encoding": "identity"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            if e.code == 403:
                raise SECError("SEC returned 403 - check SEC_USER_AGENT, or you're rate limited")
            if e.code == 404:
                return None
            raise
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(3)
                continue
            raise
    return None


# ---------------------------------------------------------------- parsing
def parse_feed(xml_text):
    """Atom feed -> [{acc, url, filed}] (deduped; each filing is listed for issuer and owner)."""
    out, seen = [], set()
    root = ET.fromstring(xml_text)
    for e in root.findall(f"{ATOM}entry"):
        cat = e.find(f"{ATOM}category")
        if cat is not None and cat.get("term") not in ("4",):
            continue
        idt = (e.findtext(f"{ATOM}id") or "")
        m = re.search(r"accession-number=([\d-]+)", idt)
        link = e.find(f"{ATOM}link")
        if not m or link is None:
            continue
        acc = m.group(1)
        if acc in seen:
            continue
        seen.add(acc)
        folder = link.get("href", "").rsplit("/", 1)[0]
        out.append({"acc": acc, "url": f"{folder}/{acc}.txt",
                    "filed": (e.findtext(f"{ATOM}updated") or "")[:10]})
    return out


def parse_daily_index(text):
    """form.YYYYMMDD.idx -> [{acc, url, filed}] for Form 4 (not 4/A)."""
    out = []
    started = False
    for line in text.splitlines():
        if line.startswith("-----"):
            started = True
            continue
        if not started or not line.strip():
            continue
        parts = line.split()
        if parts[0] != "4" or len(parts) < 5:
            continue
        path, filed = parts[-1], parts[-2]
        acc = path.rsplit("/", 1)[-1].replace(".txt", "")
        filed = f"{filed[:4]}-{filed[4:6]}-{filed[6:8]}" if len(filed) == 8 else filed
        out.append({"acc": acc, "url": ARCHIVES + path, "filed": filed})
    return out


def _txt(el, path):
    v = el.find(path)
    if v is None:
        return ""
    inner = v.find("value")
    return ((inner.text if inner is not None else v.text) or "").strip()


def _flag(el, path):
    return _txt(el, path).lower() in ("1", "true")


def _num(s):
    try:
        return float(s.replace(",", ""))
    except Exception:
        return None


def clean_ticker(t):
    t = (t or "").strip().upper().lstrip("$")
    t = re.split(r"[\s,;]+", t)[0] if t else ""
    if t in ("NONE", "NA", "N/A", "NULL", "TBD") or "/" in t:
        return ""
    return t if re.fullmatch(r"[A-Z]{1,5}([.-][A-Z]{1,2})?", t) else ""


def extract_xml(txt):
    for m in re.finditer(r"<XML>(.*?)</XML>", txt or "", re.S | re.I):
        body = m.group(1).strip()
        if "<ownershipDocument" in body:
            return body
    return None


def parse_form4(xml_text):
    """Return {ticker, issuer, owner, role, top_officer, plan, buys:[{date, shares, price}]} or None."""
    root = ET.fromstring(xml_text)
    if (root.findtext("documentType") or "").strip() != "4":
        return None
    iss = root.find("issuer")
    ticker = clean_ticker(iss.findtext("issuerTradingSymbol") if iss is not None else "")
    issuer = (iss.findtext("issuerName") or "").strip() if iss is not None else ""
    cik = (iss.findtext("issuerCik") or "").strip().lstrip("0") if iss is not None else ""
    owners, roles, top = [], [], False
    for ro in root.findall("reportingOwner"):
        owners.append((ro.findtext("reportingOwnerId/rptOwnerName") or "").strip())
        rel = ro.find("reportingOwnerRelationship")
        if rel is None:
            continue
        title = (rel.findtext("officerTitle") or "").strip()
        if _flag(rel, "isOfficer"):
            roles.append(title or "Officer")
            top = top or bool(TOP_TITLES.search(title))
        if _flag(rel, "isDirector"):
            roles.append("Director")
        if _flag(rel, "isTenPercentOwner"):
            roles.append("10% owner")
    plan = _flag(root, "aff10b5One")
    buys, sells = [], []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = _txt(t, "transactionCoding/transactionCode")
        ad = _txt(t, "transactionAmounts/transactionAcquiredDisposedCode")
        shares = _num(_txt(t, "transactionAmounts/transactionShares"))
        price = _num(_txt(t, "transactionAmounts/transactionPricePerShare"))
        if not shares:
            continue
        row = {"date": _txt(t, "transactionDate")[:10], "shares": shares, "price": price or 0.0}
        if code == "P" and ad == "A" and price:
            buys.append(row)
        elif code == "S" and ad == "D":      # open-market / private sale (not tax withholding, not gifts)
            sells.append(row)
    return {"ticker": ticker, "cik": cik, "issuer": issuer, "owner": owners[0] if owners else "?",
            "role": ", ".join(dict.fromkeys(roles)) or "Other", "top_officer": top,
            "plan": plan, "buys": buys, "sells": sells}


# ---------------------------------------------------------------- SEC ticker map
TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"


class TickerMap:
    """SEC's official CIK -> [(ticker, exchange)] list, refreshed daily."""

    def __init__(self):
        self.by_cik, self.loaded = {}, 0.0
        self.path = Path(config.DB_PATH).parent / "sec_tickers.json"

    def _load(self):
        if time.time() - self.loaded < 86400 and self.by_cik:
            return
        raw = None
        if self.path.exists() and time.time() - self.path.stat().st_mtime < 86400:
            raw = self.path.read_text()
        else:
            try:
                raw = sec_get(TICKERS_URL)
                if raw:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    self.path.write_text(raw)
            except Exception:
                raw = self.path.read_text() if self.path.exists() else None   # stale copy beats none
        if not raw:
            return
        js = json.loads(raw)
        idx = {f: i for i, f in enumerate(js["fields"])}
        m = {}
        for row in js["data"]:
            m.setdefault(str(row[idx["cik"]]), []).append(
                ((row[idx["ticker"]] or "").upper(), row[idx["exchange"]] or ""))
        self.by_cik, self.loaded = m, time.time()

    def cik_for(self, ticker):
        self._load()
        ticker = (ticker or "").upper()
        for cik, opts in self.by_cik.items():
            if any(t == ticker for t, _ in opts):
                return cik
        return None

    def resolve(self, cik, filed_ticker):
        """-> (ticker, exchange). exchange '' = unknown (not in SEC list)."""
        self._load()
        opts = self.by_cik.get(cik or "")
        if not opts:
            return filed_ticker, ""
        for t, ex in opts:
            if t == filed_ticker:
                return t, ex
        listed = [o for o in opts if o[1] and o[1] != "OTC"]
        return (listed or opts)[0]


# ---------------------------------------------------------------- storage / signals
class Form4Source:
    def __init__(self, db: DB, broker: PaperBroker):
        self.db, self.broker = db, broker
        self.db.c.executescript(SCHEMA)
        self.last_poll = 0.0
        self.tickers = TickerMap()

    def _seen(self, acc):
        return bool(self.db.q("SELECT 1 FROM form4_seen WHERE acc=?", (acc,)))

    def ingest(self, filing, parsed):
        """Store qualifying purchases. Returns ticker if anything was stored."""
        self.db.x("INSERT OR IGNORE INTO form4_seen(acc,ts) VALUES(?,?)", (filing["acc"], now()))
        if not parsed or not (parsed["buys"] or parsed.get("sells")):
            return None
        if not config.MOCK:
            t, ex = self.tickers.resolve(parsed.get("cik"), parsed["ticker"])
            if t != parsed["ticker"] and t:
                print(f"ticker fix: {parsed['issuer']} {parsed['ticker'] or '?'} -> {t}", flush=True)
            if ex == "OTC" and config.SKIP_OTC:
                return None
            parsed = dict(parsed, ticker=clean_ticker(t))
        if not parsed["ticker"]:
            return None
        cutoff = (date.today() - timedelta(days=config.MAX_TXN_AGE_DAYS)).isoformat()
        sold = False
        for s in parsed.get("sells") or []:
            self.db.x("""INSERT OR IGNORE INTO insider_sells
                (acc,filed,ticker,owner,txn_date,shares,price,value,plan) VALUES(?,?,?,?,?,?,?,?,?)""",
                      (filing["acc"], filing["filed"], parsed["ticker"], parsed["owner"], s["date"],
                       s["shares"], s["price"], s["shares"] * s["price"], int(parsed["plan"])))
            sold = True
        if sold:
            self.insider_exits(parsed["ticker"])
        stored = None
        for b in parsed["buys"]:
            value = b["shares"] * b["price"]
            if b["price"] < config.MIN_PRICE or (b["date"] and b["date"] < cutoff):
                continue
            self.db.x("""INSERT OR IGNORE INTO insider_buys
                (acc,filed,ticker,issuer,owner,role,top_officer,txn_date,shares,price,value,plan)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (filing["acc"], filing["filed"], parsed["ticker"], parsed["issuer"], parsed["owner"],
                       parsed["role"], int(parsed["top_officer"]), b["date"], b["shares"], b["price"],
                       value, int(parsed["plan"])))
            stored = parsed["ticker"]
        return stored

    def evaluate(self, ticker):
        since = (date.today() - timedelta(days=config.CLUSTER_DAYS)).isoformat()
        rows = self.db.q("""SELECT owner, COALESCE(MAX(CASE WHEN top_officer=1 THEN role END), MAX(role)) role,
                                   MAX(top_officer) top, SUM(value) v, MAX(plan) plan
                            FROM insider_buys WHERE ticker=? AND txn_date>=? GROUP BY owner""",
                         (ticker, since))
        rows = [r for r in rows if r["v"] >= config.MIN_BUY_VALUE and not r["plan"]]
        if not rows:
            return
        total = sum(r["v"] for r in rows)
        big = [r for r in rows if r["top"] and r["v"] >= config.BIG_BUY]
        if len(rows) >= config.CLUSTER_MIN:
            kind = "cluster"
            detail = f"{len(rows)} insiders bought ${total:,.0f} in {config.CLUSTER_DAYS}d: " + \
                     "; ".join(f"{r['owner']} ({r['role']}) ${r['v']:,.0f}" for r in rows[:4])
        elif big:
            kind = "big buy"
            r = big[0]
            detail = f"{r['owner']} ({r['role']}) bought ${r['v']:,.0f}"
        else:
            return
        cool = (datetime.now(timezone.utc) - timedelta(days=config.COOLDOWN_DAYS)).isoformat()
        if self.db.q("SELECT 1 FROM signals WHERE ticker=? AND acted=1 AND ts>=?", (ticker, cool)):
            return
        if self.db.q("SELECT 1 FROM positions WHERE symbol=? AND status='open'", (ticker.replace(".", "-"),)):
            return
        sid = self.db.x("INSERT INTO signals(ts,ticker,kind,detail,acted,note) VALUES(?,?,?,?,1,'')",
                        (now(), ticker, kind, detail))
        for r in (rows if kind == "cluster" else big[:1]):
            self.db.x("INSERT OR IGNORE INTO signal_owners(sid,owner) VALUES(?,?)", (sid, r["owner"]))
        self.db.log(f"Insider {kind}: {ticker} - {detail} -> copying")
        self.broker.submit(SOURCE, sid, ticker.replace(".", "-"), "buy", f"insider {kind}")

    def owners(self, sid):
        """Insiders whose buying triggered signal `sid` (rebuilt from the buys for older signals)."""
        got = [r["owner"] for r in self.db.q("SELECT owner FROM signal_owners WHERE sid=?", (sid,))]
        if got:
            return got
        s = self.db.q("SELECT ticker, ts FROM signals WHERE id=?", (sid,))
        if not s:
            return []
        rows = self.db.q("""SELECT owner, SUM(value) v FROM insider_buys
                            WHERE ticker=? AND plan=0 AND txn_date>=date(?, ?) AND txn_date<=date(?)
                            GROUP BY owner HAVING v>=?""",
                         (s[0]["ticker"], s[0]["ts"][:10], f"-{config.CLUSTER_DAYS + 1} day", s[0]["ts"][:10],
                          config.MIN_BUY_VALUE))
        for r in rows:
            self.db.x("INSERT OR IGNORE INTO signal_owners(sid,owner) VALUES(?,?)", (sid, r["owner"]))
        return [r["owner"] for r in rows]

    def insider_exits(self, ticker=None):
        """Sell a copy once any insider behind its signal reports selling that stock after our buy."""
        if os.environ.get("FORM4_EXIT_ON_SELL", "1") != "1":
            return
        q = "SELECT * FROM positions WHERE status='open' AND username=?"
        args = [SOURCE]
        if ticker:
            q += " AND symbol=?"
            args.append(ticker.replace(".", "-"))
        plan_ok = os.environ.get("FORM4_EXIT_ON_PLAN_SALE", "1") == "1"
        for p in self.db.q(q, args):
            who = self.owners(p["src_pid"])
            if not who:
                continue
            marks = ",".join("?" * len(who))
            hit = self.db.q(f"""SELECT owner, txn_date, SUM(value) v, MAX(plan) plan FROM insider_sells
                                WHERE ticker=? AND owner IN ({marks}) AND txn_date>=? {'' if plan_ok else 'AND plan=0'}
                                GROUP BY owner, txn_date ORDER BY txn_date LIMIT 1""",
                            (p["symbol"].replace("-", "."), *who, p["entry_ts"][:10]))
            if not hit:
                continue
            pending = self.db.q("SELECT 1 FROM orders WHERE status='pending' AND side='sell' "
                                "AND username=? AND src_pid=?", (SOURCE, p["src_pid"]))
            if pending:
                continue
            h = hit[0]
            self.db.log(f"{p['symbol']}: {h['owner']} sold ${h['v']:,.0f} on {h['txn_date']}"
                        f"{' (10b5-1 plan)' if h['plan'] else ''} -> selling copy")
            self.broker.submit(SOURCE, p["src_pid"], p["symbol"], "sell", "insider sold")

    def expire(self):
        if config.HOLD_DAYS <= 0:
            return                      # no time limit: hold until an insider behind the signal sells
        cutoff = (datetime.now(timezone.utc) - timedelta(days=config.HOLD_DAYS)).isoformat()
        for p in self.db.q("SELECT * FROM positions WHERE status='open' AND username=? AND entry_ts<?",
                           (SOURCE, cutoff)):
            pending = self.db.q("SELECT 1 FROM orders WHERE status='pending' AND side='sell' "
                                "AND username=? AND src_pid=?", (SOURCE, p["src_pid"]))
            if not pending:
                self.db.log(f"{p['symbol']}: {config.HOLD_DAYS}-day hold reached -> selling")
                self.broker.submit(SOURCE, p["src_pid"], p["symbol"], "sell", "hold period")

    # ---------------------------------------------------------- live poll
    def poll(self, max_fetch=200):
        if config.MOCK:
            return self._mock_poll()
        filings = []
        for page in range(config.FORM4_PAGES):
            xml_text = sec_get(FEED.format(start=page * 100))
            if not xml_text:
                break
            batch = parse_feed(xml_text)
            new = [f for f in batch if not self._seen(f["acc"])]
            filings += new
            if len(new) < len(batch):    # reached filings we've already processed
                break
        touched, fetched = set(), 0
        for f in reversed(filings[:max_fetch]):          # oldest first
            alive()
            txt = sec_get(f["url"])
            fetched += 1
            parsed = None
            try:
                x = extract_xml(txt)
                parsed = parse_form4(x) if x else None
            except ET.ParseError:
                pass
            t = self.ingest(f, parsed)
            if t:
                touched.add(t)
        for t in touched:
            self.evaluate(t)
        self.expire()
        self.db.set("form4_last_poll", now())
        if fetched:
            self.db.log(f"Form 4: read {fetched} new filings, {len(touched)} with insider buys")

    def backfill(self, days=7):
        """Load the last N business days of Form 4 buys (no trades) so clusters have history."""
        d, done, misses = date.today(), 0, 0
        while done < days:
            if misses > 5:
                raise SECError("no daily index files reachable - check SEC_USER_AGENT")
            d -= timedelta(days=1)
            if d.weekday() >= 5:
                continue
            done += 1
            try:
                idx = sec_get(DAILY_INDEX.format(y=d.year, q=(d.month - 1) // 3 + 1, d=d.strftime("%Y%m%d")))
            except SECError:
                idx = None   # SEC answers 403 (not 404) for days with no index, e.g. federal holidays
            if not idx:
                print(f"{d}: no daily index (holiday?), skipping", flush=True)
                done -= 1
                misses += 1
                continue
            misses = 0
            filings = [f for f in parse_daily_index(idx) if not self._seen(f["acc"])]
            print(f"{d}: {len(filings)} Form 4 filings to read", flush=True)
            for i, f in enumerate(filings, 1):
                try:
                    x = extract_xml(sec_get(f["url"]))
                    self.ingest(f, parse_form4(x) if x else None)
                except ET.ParseError:
                    self.ingest(f, None)
                if i % 250 == 0:
                    print(f"  {i}/{len(filings)}", flush=True)
        n = self.db.q("SELECT COUNT(*) n FROM insider_buys")[0]["n"]
        self.db.log(f"Form 4 backfill done: {n} insider purchases on file")

    # ---------------------------------------------------------- mock
    def _mock_poll(self):
        rng = random.Random()
        tickers = ["AAPL", "SOFI", "PLTR", "F", "KO", "XOM", "INTC", "PFE", "T", "BAC"]
        names = ["J. Smith", "A. Lee", "R. Patel", "M. Garcia", "K. Chen", "D. Brown"]
        touched = set()
        for _ in range(rng.randint(0, 3)):
            acc = f"mock-{rng.randrange(10**9)}"
            t = rng.choice(tickers)
            role = rng.choice(["Director", "Director", "CEO", "CFO", "10% owner"])
            parsed = {"ticker": t, "issuer": f"{t} Inc", "owner": rng.choice(names),
                      "role": role, "top_officer": role in ("CEO", "CFO"), "plan": False,
                      "buys": [{"date": date.today().isoformat(), "shares": rng.randint(500, 20000),
                                "price": round(rng.uniform(5, 200), 2)}]}
            if self.ingest({"acc": acc, "filed": date.today().isoformat()}, parsed):
                touched.add(t)
        for t in touched:
            self.evaluate(t)
        self.expire()
        self.db.set("form4_last_poll", now())
