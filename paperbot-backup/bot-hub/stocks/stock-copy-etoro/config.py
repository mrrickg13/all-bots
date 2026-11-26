"""Settings: read from .env next to this file, then the environment."""
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip().rstrip("\r")
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].split("\t#", 1)[0].strip().strip('"').strip("'")
        if v.startswith("#"):
            v = ""
        os.environ[k.strip()] = v  # .env wins over stale shell exports


_load_env(BASE / ".env")


def _f(name, default):
    return float(os.environ.get(name, default))


def _i(name, default):
    return int(os.environ.get(name, default))


ETORO_API_KEY = os.environ.get("ETORO_API_KEY", "")
ETORO_USER_KEY = os.environ.get("ETORO_USER_KEY", "")
# MOCK=1 runs on fake traders/prices so the whole pipeline can be exercised without keys
MOCK = os.environ.get("MOCK", "0") == "1"

DB_PATH = os.environ.get("DB_PATH", str(BASE / "data" / "stockcopy.db"))
DASH_HOST = os.environ.get("DASH_HOST", "0.0.0.0")
DASH_PORT = _i("DASH_PORT", 8090)

# Paper account
START_CASH = _f("START_CASH", 2000)
COPY_SIZE = _f("COPY_SIZE", 100)          # $ per copied buy
STOP_LOSS_PCT = _f("STOP_LOSS_PCT", 15)   # hard stop per position, %
MAX_OPEN = _i("MAX_OPEN", 20)

# Scout
SCOUT_PERIOD = os.environ.get("SCOUT_PERIOD", "SixMonthsAgo")
SCOUT_PAGES = _i("SCOUT_PAGES", 3)          # x100 rows
SCOUT_SORT = os.environ.get("SCOUT_SORT", "-copiers")  # eToro rankings sort, e.g. -copiers, -gain
WATCH_COUNT = _i("WATCH_COUNT", 10)
MAX_RISK = _i("MAX_RISK", 6)                # eToro risk score 1-10
MIN_TRADES = _i("MIN_TRADES", 20)
MAX_DRAWDOWN = _f("MAX_DRAWDOWN", 0.30)     # peak-to-valley, fraction
# Scout ranking. alpha = return the trader earned beyond what their market exposure explains
# (from their daily account returns vs BENCH), per unit of their own trader-specific risk.
# excess = the older rule: period return minus BENCH, per unit of drawdown.
SCOUT_SCORE = os.environ.get("SCOUT_SCORE", "alpha")
MAX_BETA = _f("MAX_BETA", 1.3)              # skip traders who move more than 1.3x the benchmark
MIN_ALPHA = _f("MIN_ALPHA", 0.05)           # at least 5%/yr beyond their market exposure (skips closet indexers)
# The bot copies only US-stock buys. A trader whose account barely moves with the US market
# earns their return elsewhere (non-US, commodities, shorts, cash), so their record says little
# about the trades we'd copy.
MIN_CORR = _f("MIN_CORR", 0.4)
MIN_HISTORY_DAYS = _i("MIN_HISTORY_DAYS", 120)  # trading days of account history needed to judge
SCOUT_POOL = _i("SCOUT_POOL", 0)            # candidates checked in detail; 0 = 5 x WATCH_COUNT
MIN_US_PCT = _f("MIN_US_PCT", 0.40)         # share of portfolio in US stocks/ETFs
MAX_LEVERAGE = _i("MAX_LEVERAGE", 2)
MIN_POS_PCT = _f("MIN_POS_PCT", 1.0)        # copy lots >= min(this %, trader's average position %)
MIN_POS_FLOOR = _f("MIN_POS_FLOOR", 0.1)    # ...but never below this % (dust)
SIZE_MODE = os.environ.get("SIZE_MODE", "relative")  # relative | fixed (fixed = MIN_POS_PCT only)
MAX_PER_SYMBOL = _i("MAX_PER_SYMBOL", 2)    # max copies of one stock from one trader
MAX_SYMBOL_TOTAL = _i("MAX_SYMBOL_TOTAL", 2)  # max open positions in one stock across everyone (0 = off)
MAX_GROUP_PCT = _f("MAX_GROUP_PCT", 35)     # max % of equity in one industry group (0 = off)
BENCH = os.environ.get("BENCH", "QQQ")      # benchmark for "vs market" numbers
MAX_PER_TRADER = _i("MAX_PER_TRADER", 8)    # max open copies from one eToro trader (0 = off)
# Leveraged / inverse funds: they pass eToro's own leverage check but move 2-3x (or backwards).
# Never copied. Add more in .env as a comma list; SKIP_SYMBOLS= (blank) turns the list off.
_LEVERAGED = ("TQQQ,SQQQ,QLD,QID,PSQ,UPRO,SPXL,SPXS,SPXU,SSO,SDS,SH,UDOW,SDOW,DOG,TNA,TZA,RWM,"
              "SOXL,SOXS,USD,TECL,TECS,FNGU,FNGD,FAS,FAZ,LABU,LABD,NUGT,DUST,JNUG,JDST,YINN,YANG,"
              "NVDL,NVDU,NVDX,NVDD,TSLL,TSLQ,TSLT,CONL,MSTU,MSTX,MSTZ,BITX,BITU,ETHU,AMDL,AAPU,"
              "UVXY,UVIX,SVXY,SVIX,UCO,SCO,BOIL,KOLD,ERX,ERY,GUSH,DRIP,DFEN,WEBL,BULZ,SPUU,UWM,TWM")
SKIP_SYMBOLS = {s.strip().upper() for s in os.environ.get("SKIP_SYMBOLS", _LEVERAGED).split(",") if s.strip()}
ACTIVE_DAYS = _i("ACTIVE_DAYS", 14)

# Which signal sources to run: etoro, form4
SOURCES = [s.strip() for s in os.environ.get("SOURCES", "etoro,form4").split(",") if s.strip()]

# SEC EDGAR (Form 4 insider buys). SEC requires a contact in the User-Agent.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "")
FORM4_POLL_SECONDS = _i("FORM4_POLL_SECONDS", 180)
FORM4_PAGES = _i("FORM4_PAGES", 3)              # x100 newest filings per poll
CLUSTER_MIN = _i("CLUSTER_MIN", 2)              # distinct insiders buying the same stock...
CLUSTER_DAYS = _i("CLUSTER_DAYS", 7)            # ...within this many days
MIN_BUY_VALUE = _f("MIN_BUY_VALUE", 25000)      # ignore small open-market buys
BIG_BUY = _f("BIG_BUY", 250000)                 # single officer buy this big is a signal on its own
MIN_PRICE = _f("MIN_PRICE", 3)                  # skip penny stocks
SKIP_OTC = os.environ.get("SKIP_OTC", "1") == "1"  # only Nasdaq/NYSE/CBOE listings
MAX_TXN_AGE_DAYS = _i("MAX_TXN_AGE_DAYS", 10)   # skip late filings about old trades
HOLD_DAYS = _i("HOLD_DAYS", 30)                 # time exit for insider-signal positions
COOLDOWN_DAYS = _i("COOLDOWN_DAYS", 30)         # don't re-buy the same ticker sooner

# eToro copy sizing: equal = COPY_SIZE every time; conviction = COPY_SIZE x (this position's
# share of the trader's book / their average position), clamped to SIZE_MIN_MULT..SIZE_MAX_MULT.
# A trader's average-sized position gets COPY_SIZE; one they made 3x bigger gets 3x.
COPY_SIZING = os.environ.get("COPY_SIZING", "equal")
SIZE_MIN_MULT = _f("SIZE_MIN_MULT", 0.5)
SIZE_MAX_MULT = _f("SIZE_MAX_MULT", 3.0)
# Window start for "trader's own return since"; blank = day of this bot's first trade
TRADER_GAIN_START = os.environ.get("TRADER_GAIN_START", "")

# SwingRank shadow tags (measurement only - never changes a trade). Blank = off.
# e.g. http://127.0.0.1:8091  (the port `python -m swingrank serve` listens on)
SWINGRANK_URL = os.environ.get("SWINGRANK_URL", "")
SWINGRANK_TIMEOUT = _f("SWINGRANK_TIMEOUT", 3)

# Loop timing (seconds)
POLL_SECONDS = _i("POLL_SECONDS", 90)
POLL_WORKERS = _i("POLL_WORKERS", 5)        # parallel eToro portfolio fetches
PRICE_SECONDS = _i("PRICE_SECONDS", 60)
SCOUT_HOURS = _i("SCOUT_HOURS", 168)        # weekly: a steady list lets each trader build a record
