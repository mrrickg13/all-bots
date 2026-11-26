"""What people are saying ahead of a report — one collector per source.

Every collector returns a list of posts:
    {source, id, ticker, created (ISO), author, text, url, tag}
`tag` is the poster's own label where the source has one (StockTwits Bullish/Bearish), else "".
Every collector fails soft: a blocked or rate-limited source returns [] and logs why, so one
dead source never stops the nightly run.

Sources
  news       Google News RSS search (free, no key)
  yahoo      Yahoo Finance headlines via yfinance (free)
  stocktwits public symbol stream, with users' Bullish/Bearish tags (free, no key; may block)
  reddit     official API if REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET are set (free app), else the
             public JSON search (often rate-limited)
  x          X recent search, pay-per-use (X_BEARER_TOKEN); capped by X_EXPECT_MAX_POSTS per run
  x_elite    posts already collected from the traders in weights/x_accounts.yaml
"""
from __future__ import annotations

import hashlib
import html
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

log = logging.getLogger(__name__)
UA = {"User-Agent": "swingrank/0.1 (personal research tool)"}
REDDIT_SUBS = "wallstreetbets+stocks+investing+StockMarket+options+ValueInvesting+SecurityAnalysis+earnings"
TAG = re.compile(r"<[^>]+>")


class Gate:
    """Minimum gap between calls to one host, shared across threads."""
    def __init__(self, gap: float):
        self.gap, self._t, self._lock = gap, 0.0, threading.Lock()

    def wait(self):
        with self._lock:
            now = time.monotonic()
            if now < self._t:
                time.sleep(self._t - now)
            self._t = max(now, self._t) + self.gap


GATES = {"news": Gate(1.0), "stocktwits": Gate(2.0), "reddit": Gate(1.1), "x": Gate(1.0), "yahoo": Gate(0.6)}
_dead: dict[str, str] = {}          # source -> reason, once a source blocks us we stop asking tonight


def _iso(dt) -> str:
    if isinstance(dt, (int, float)):
        dt = datetime.fromtimestamp(dt, tz=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAG.sub(" ", s or ""))).strip()


def _get(source: str, url: str, **kw):
    if source in _dead:
        return None
    GATES[source].wait()
    try:
        r = requests.get(url, timeout=25, headers={**UA, **kw.pop("headers", {})}, **kw)
    except Exception as e:
        log.debug("%s: %s", source, e)
        return None
    if r.status_code in (401, 402, 403) or (r.status_code == 429 and source != "x"):
        _dead[source] = f"HTTP {r.status_code}"
        log.warning("chatter: %s returned %s — skipping it for the rest of this run", source, r.status_code)
        return None
    if r.status_code >= 400:
        log.debug("%s: HTTP %s %s", source, r.status_code, r.text[:120])
        return None
    return r


# ------------------------------------------------------------------ news

def parse_google_rss(xml_text: str, ticker: str) -> list[dict]:
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for it in root.iter("item"):
        title = _clean(it.findtext("title") or "")
        link = it.findtext("link") or ""
        pub = it.findtext("pubDate")
        try:
            created = _iso(parsedate_to_datetime(pub)) if pub else _iso(datetime.now(timezone.utc))
        except Exception:
            created = _iso(datetime.now(timezone.utc))
        src = it.find("source")
        out.append({"source": "news", "id": hashlib.sha1(link.encode()).hexdigest()[:16], "ticker": ticker,
                    "created": created, "author": src.text if src is not None else "",
                    "text": title, "url": link, "tag": ""})
    return out


def google_news(ticker: str, name: str | None, days: int = 14) -> list[dict]:
    who = f'"{name}"' if name else ticker
    q = f'{who} ({ticker} OR stock) (earnings OR quarter OR guidance OR preview OR expectations) when:{days}d'
    r = _get("news", "https://news.google.com/rss/search",
             params={"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    return parse_google_rss(r.text, ticker)[:40] if r is not None else []


def yahoo_news(ticker: str) -> list[dict]:
    if "yahoo" in _dead:
        return []
    GATES["yahoo"].wait()
    try:
        from .yahoo import _yf
        tk = _yf().Ticker(ticker)
        items = []
        if hasattr(tk, "get_news"):                              # newer yfinance
            try:
                items = tk.get_news(count=30) or []
            except Exception:
                items = []
        if not items:
            items = tk.news or []
    except Exception as e:
        if "yahoo_warned" not in _dead:
            _dead["yahoo_warned"] = str(e)[:80]
            log.warning("chatter: yahoo news failed (%s)", e)
        return []
    out = []
    for n in items[:30]:
        c = n.get("content") or n                                # yfinance changed shape over versions
        title = c.get("title") or ""
        summ = c.get("summary") or c.get("description") or ""
        url = ((c.get("canonicalUrl") or {}).get("url") if isinstance(c.get("canonicalUrl"), dict)
               else c.get("link")) or ""
        pub = c.get("pubDate") or c.get("providerPublishTime")
        try:
            created = _iso(pub) if isinstance(pub, (int, float)) else _iso(datetime.fromisoformat(str(pub).replace("Z", "+00:00")))
        except Exception:
            created = _iso(datetime.now(timezone.utc))
        prov = c.get("provider")
        out.append({"source": "yahoo", "id": str(c.get("id") or n.get("uuid") or hashlib.sha1(title.encode()).hexdigest()[:16]),
                    "ticker": ticker, "created": created,
                    "author": prov.get("displayName", "") if isinstance(prov, dict) else str(c.get("publisher", "")),
                    "text": _clean(f"{title}. {summ}")[:600], "url": url, "tag": ""})
    return out


# ------------------------------------------------------------- stocktwits

def parse_stocktwits(data: dict, ticker: str) -> list[dict]:
    out = []
    for m in (data or {}).get("messages", []):
        sent = ((m.get("entities") or {}).get("sentiment") or {}) or {}
        out.append({"source": "stocktwits", "id": str(m.get("id")), "ticker": ticker,
                    "created": str(m.get("created_at", "")).replace("Z", "+00:00"),
                    "author": (m.get("user") or {}).get("username", ""),
                    "text": _clean(m.get("body", ""))[:600],
                    "url": f"https://stocktwits.com/message/{m.get('id')}",
                    "tag": (sent.get("basic") or "").lower()})
    return out


def stocktwits(ticker: str) -> list[dict]:
    r = _get("stocktwits", f"https://api.stocktwits.com/api/2/streams/symbol/{ticker.replace('-', '.')}.json")
    if r is None:
        return []
    try:
        return parse_stocktwits(r.json(), ticker)
    except ValueError:
        _dead["stocktwits"] = "not JSON (blocked)"
        return []


# ----------------------------------------------------------------- reddit

_reddit_token: dict = {}


def _reddit_auth() -> str | None:
    cid, sec = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    if not cid or not sec:
        return None
    if _reddit_token.get("exp", 0) > time.time() + 60:
        return _reddit_token["tok"]
    try:
        r = requests.post("https://www.reddit.com/api/v1/access_token", auth=(cid, sec),
                          data={"grant_type": "client_credentials"}, headers=UA, timeout=20)
        r.raise_for_status()
        d = r.json()
        _reddit_token.update(tok=d["access_token"], exp=time.time() + float(d.get("expires_in", 3600)))
        return _reddit_token["tok"]
    except Exception as e:
        log.warning("reddit auth failed: %s", e)
        return None


def parse_reddit(data: dict, ticker: str) -> list[dict]:
    out = []
    for ch in ((data or {}).get("data") or {}).get("children", []):
        d = ch.get("data") or {}
        text = _clean(f"{d.get('title', '')}. {d.get('selftext', '')}")[:800]
        out.append({"source": "reddit", "id": str(d.get("id")), "ticker": ticker,
                    "created": _iso(float(d.get("created_utc", time.time()))),
                    "author": f"r/{d.get('subreddit', '')}", "text": text,
                    "url": "https://reddit.com" + str(d.get("permalink", "")), "tag": ""})
    return out


def reddit(ticker: str, name: str | None) -> list[dict]:
    q = f'"{ticker}" OR "${ticker}"' + (f' OR "{name}"' if name else "")
    tok = _reddit_auth()
    if tok:
        r = _get("reddit", f"https://oauth.reddit.com/r/{REDDIT_SUBS}/search",
                 headers={"Authorization": f"bearer {tok}"},
                 params={"q": q, "restrict_sr": 1, "sort": "new", "t": "month", "limit": 50})
    else:
        r = _get("reddit", f"https://www.reddit.com/r/{REDDIT_SUBS}/search.json",
                 params={"q": q, "restrict_sr": 1, "sort": "new", "t": "month", "limit": 50})
    if r is None:
        return []
    try:
        posts = parse_reddit(r.json(), ticker)
    except ValueError:
        return []
    return [p for p in posts if mentions(p["text"], ticker, name)]


def mentions(text: str, ticker: str, name: str | None) -> bool:
    """Ticker as a whole word (case-sensitive: 'ALL' must not match 'all'), $TICKER, or the company name."""
    if re.search(rf"(?<![A-Za-z]){re.escape(ticker)}(?![A-Za-z])", text):
        return True
    if re.search(rf"\${re.escape(ticker)}\b", text, re.I):
        return True
    return bool(name) and name.lower() in text.lower()


# ---------------------------------------------------------------------- x

class XBudget:
    def __init__(self, n: int):
        self.left, self._lock = n, threading.Lock()

    def take(self, n: int) -> int:
        with self._lock:
            k = max(0, min(n, self.left))
            self.left -= k
            return k


def parse_x(data: dict, ticker: str) -> list[dict]:
    users = {u["id"]: u.get("username", "") for u in ((data or {}).get("includes") or {}).get("users", [])}
    out = []
    for t in (data or {}).get("data", []) or []:
        out.append({"source": "x", "id": str(t["id"]), "ticker": ticker,
                    "created": str(t.get("created_at", "")).replace("Z", "+00:00"),
                    "author": "@" + users.get(t.get("author_id"), ""), "text": _clean(t.get("text", ""))[:600],
                    "url": f"https://x.com/i/status/{t['id']}", "tag": ""})
    return out


def x_search(ticker: str, budget: XBudget) -> list[dict]:
    tok = os.environ.get("X_BEARER_TOKEN")
    if not tok or "x" in _dead:
        return []
    n = budget.take(int(os.environ.get("X_EXPECT_PER_TICKER", 10)))
    if n < 10:
        return []
    q = f"${ticker} (earnings OR beat OR miss OR guidance OR quarter OR whisper OR ER) -is:retweet lang:en"
    r = _get("x", "https://api.x.com/2/tweets/search/recent", headers={"Authorization": f"Bearer {tok}"},
             params={"query": q, "max_results": max(10, min(100, n)), "tweet.fields": "created_at,author_id",
                     "expansions": "author_id", "user.fields": "username"})
    if r is None:
        return []
    try:
        return parse_x(r.json(), ticker)
    except ValueError:
        return []


def x_elite(con, ticker: str, days: int = 14) -> list[dict]:
    try:
        rows = con.execute("SELECT id, author, created_at, text FROM x_posts WHERE created_at >= ? "
                           "AND (' ' || cashtags || ' ') LIKE ?",
                           ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(),
                            f"%{ticker}%")).fetchall()
    except Exception:
        return []
    return [{"source": "x_elite", "id": str(i), "ticker": ticker, "created": c, "author": "@" + a,
             "text": _clean(t)[:600], "url": f"https://x.com/{a}/status/{i}", "tag": ""} for i, a, c, t in rows]


SUFFIX = re.compile(r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|holdings?|group|ltd|limited|plc|"
                    r"n\.?v|s\.?a|l\.?p|class [a-c]|common stock|the)\.?$", re.I)


def short_name(name: str | None) -> str | None:
    """'The Hershey Company' -> 'Hershey', 'Hasbro, Inc.' -> 'Hasbro'. Too-short names -> None."""
    if not name:
        return None
    n = re.sub(r"^the\s+", "", str(name).strip(), flags=re.I)
    for _ in range(3):
        n2 = SUFFIX.sub("", n).strip(" ,.")
        if n2 == n:
            break
        n = n2
    if len(n) >= 4:
        return n
    full = re.sub(r"[,.]+$", "", str(name).strip())        # 'APA Corporation': short names are too ambiguous alone
    return full if len(full) >= 6 else None


def dead_sources() -> dict[str, str]:
    return {k: v for k, v in _dead.items() if not k.endswith("_warned")}


def reset():
    _dead.clear()
