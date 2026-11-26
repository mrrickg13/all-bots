"""Cashtag mentions by a curated list of traders, via the X API (pay-per-use).

Cost control:
  * handles -> user ids are looked up once and cached (x_accounts table)
  * timelines are read incrementally with since_id, original posts only
    (retweets and replies excluded), so each post is paid for once
  * X_MAX_POSTS_PER_RUN caps posts read per run (default 1,000 ≈ $5 at $0.005/post)
Set a monthly spend limit in the X developer console as a second guard.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yaml

from ..config import ROOT

log = logging.getLogger(__name__)

API = "https://api.x.com/2"
FIRST_LOOKBACK_DAYS = 7
CASHTAG = re.compile(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b")

SCHEMA = """
CREATE TABLE IF NOT EXISTS x_accounts (
  username TEXT PRIMARY KEY, user_id TEXT, name TEXT, description TEXT, followers INTEGER,
  resolved_at TEXT);
CREATE TABLE IF NOT EXISTS x_posts (
  id TEXT PRIMARY KEY, author TEXT, created_at TEXT, cashtags TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS ix_x_posts_created ON x_posts (created_at);
CREATE TABLE IF NOT EXISTS x_sync_log (ran_at TEXT, posts_read INTEGER, accounts INTEGER);
"""


def token() -> str | None:
    return os.environ.get("X_BEARER_TOKEN") or None


def accounts_file() -> Path:
    return Path(os.environ.get("SWINGRANK_X_ACCOUNTS", ROOT / "weights" / "x_accounts.yaml"))


def load_handles(path: Path | None = None) -> list[str]:
    data = yaml.safe_load(Path(path or accounts_file()).read_text()) or {}
    out = []
    for a in data.get("accounts") or []:
        h = (a or {}).get("handle")
        if h:
            out.append(str(h).lstrip("@").strip().lower())
    return sorted(set(out))


def _session(tok: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}", "User-Agent": "swingrank/0.1"})
    return s


def _get(s: requests.Session, path: str, params: dict) -> dict:
    for _ in range(4):
        r = s.get(f"{API}{path}", params=params, timeout=30)
        if r.status_code == 429:
            reset = float(r.headers.get("x-rate-limit-reset", time.time() + 60))
            wait = min(max(reset - time.time(), 5), 900)
            log.warning("x: rate limited, waiting %.0fs", wait)
            time.sleep(wait)
            continue
        if r.status_code in (401, 403):
            raise RuntimeError(f"X API auth/permission error {r.status_code}: {r.text[:200]}")
        if r.status_code == 402:
            raise RuntimeError(f"X API out of credits / spend limit reached: {r.text[:200]}")
        r.raise_for_status()
        return r.json()
    raise RuntimeError("X API rate-limited after retries")


def resolve(con, s: requests.Session, handles: list[str]) -> tuple[pd.DataFrame, list[str]]:
    """Cache handle -> user id. Returns (accounts, not_found)."""
    con.executescript(SCHEMA)
    known = {r[0] for r in con.execute("SELECT username FROM x_accounts")}
    todo = [h for h in handles if h not in known]
    missing: list[str] = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for i in range(0, len(todo), 100):
        batch = todo[i:i + 100]
        data = _get(s, "/users/by", {"usernames": ",".join(batch),
                                     "user.fields": "description,public_metrics"})
        found = {u["username"].lower(): u for u in data.get("data", [])}
        with con:
            for h in batch:
                u = found.get(h)
                if not u:
                    missing.append(h)
                    continue
                con.execute("INSERT OR REPLACE INTO x_accounts VALUES (?,?,?,?,?,?)", (
                    h, u["id"], u.get("name"), u.get("description"),
                    (u.get("public_metrics") or {}).get("followers_count"), now))
    accts = pd.read_sql("SELECT * FROM x_accounts", con)
    accts = accts[accts.username.isin(handles)]
    return accts, missing


def _cashtags(tweet: dict) -> list[str]:
    tags = [c.get("tag", "") for c in (tweet.get("entities") or {}).get("cashtags", [])]
    if not tags:
        tags = CASHTAG.findall(tweet.get("text", ""))
    return sorted({t.upper().replace(".", "-") for t in tags if t})


def sync(con, tok: str, handles: list[str], max_posts: int | None = None) -> dict:
    """Read new original posts for every resolved account. Returns stats."""
    max_posts = max_posts or int(os.environ.get("X_MAX_POSTS_PER_RUN", 1000))
    s = _session(tok)
    accts, missing = resolve(con, s, handles)
    if missing:
        log.warning("x: handles not found: %s", ", ".join(missing))
    read = 0
    first_start = (datetime.now(timezone.utc) - timedelta(days=FIRST_LOOKBACK_DAYS)) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    for _, a in accts.iterrows():
        if read >= max_posts:
            log.warning("x: post budget (%d) reached; remaining accounts wait for next run", max_posts)
            break
        last = con.execute("SELECT MAX(CAST(id AS INTEGER)) FROM x_posts WHERE author=?",
                           (a.username,)).fetchone()[0]
        params = {"max_results": 100, "exclude": "retweets,replies",
                  "tweet.fields": "created_at,entities"}
        if last:
            params["since_id"] = str(last)
        else:
            params["start_time"] = first_start
        rows = []
        while read < max_posts:
            params["max_results"] = max(5, min(100, max_posts - read))
            data = _get(s, f"/users/{a.user_id}/tweets", params)
            for t in data.get("data", []):
                rows.append((t["id"], a.username, t.get("created_at"), ",".join(_cashtags(t)),
                             t.get("text", "")[:500]))
            read += int((data.get("meta") or {}).get("result_count", len(data.get("data", []))))
            nxt = (data.get("meta") or {}).get("next_token")
            if not nxt:
                break
            params["pagination_token"] = nxt
        params.pop("pagination_token", None)
        if rows:
            with con:
                con.executemany("INSERT OR REPLACE INTO x_posts VALUES (?,?,?,?,?)", rows)
    with con:
        con.execute("INSERT INTO x_sync_log VALUES (?,?,?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), read, len(accts)))
    log.info("x: read %d posts from %d accounts (~$%.2f at $0.005/post)", read, len(accts), read * 0.005)
    return {"posts_read": read, "accounts": len(accts), "missing": missing}


def load_mentions(con, asof: str, days: int = 7) -> pd.DataFrame:
    """One row per (author, ticker, post) for posts created in the window ending at asof."""
    con.executescript(SCHEMA)
    end = (pd.Timestamp(asof) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    start = (pd.Timestamp(asof) - pd.Timedelta(days=days - 1)).strftime("%Y-%m-%d")
    posts = pd.read_sql("SELECT author, created_at, cashtags FROM x_posts "
                        "WHERE created_at >= ? AND created_at < ? AND cashtags != ''",
                        con, params=(start, end))
    if posts.empty:
        return pd.DataFrame(columns=["author", "created_at", "ticker"])
    posts["ticker"] = posts.cashtags.str.split(",")
    return posts.explode("ticker")[["author", "created_at", "ticker"]]


def last_sync_ok(con, asof: str, max_gap_days: int = 4) -> bool:
    """True if a sync completed recently enough that 'no mentions' really means none."""
    con.executescript(SCHEMA)
    ran = con.execute("SELECT MAX(ran_at) FROM x_sync_log").fetchone()[0]
    return bool(ran) and (pd.Timestamp(asof) - pd.Timestamp(ran[:10])).days <= max_gap_days
