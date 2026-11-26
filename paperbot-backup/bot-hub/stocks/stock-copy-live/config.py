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
MIN_US_PCT = _f("MIN_US_PCT", 0.40)         # share of portfolio in US stocks/ETFs
MAX_LEVERAGE = _i("MAX_LEVERAGE", 2)
MIN_POS_PCT = _f("MIN_POS_PCT", 1.0)        # copy lots >= min(this %, trader's average position %)
MIN_POS_FLOOR = _f("MIN_POS_FLOOR", 0.1)    # ...but never below this % (dust)
SIZE_MODE = os.environ.get("SIZE_MODE", "relative")  # relative | fixed (fixed = MIN_POS_PCT only)
MAX_PER_SYMBOL = _i("MAX_PER_SYMBOL", 2)    # max copies of one stock from one trader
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

# ---------------------------------------------------------------- live trading
# BROKER=paper keeps the simulated account; BROKER=webull trades through Webull OpenAPI.
BROKER = os.environ.get("BROKER", "paper").lower()
LIVE = os.environ.get("LIVE", "0") == "1"           # 0 = dry run: decide and log, send nothing
KILL_FILE = os.environ.get("KILL_FILE", str(BASE / "data" / "STOP"))  # exists -> no new buys
MAX_BUYS_PER_DAY = _i("MAX_BUYS_PER_DAY", 5)
MAX_DAILY_LOSS = _f("MAX_DAILY_LOSS", 50)           # $ lost today (realized + open) -> no new buys
MAX_PRICE_DRIFT_PCT = _f("MAX_PRICE_DRIFT_PCT", 3)  # Webull quote vs Yahoo reference
SIZING = os.environ.get("SIZING", "auto").lower()   # amount | shares | auto (amount, fall back to shares)
MAX_ONE_SHARE = _f("MAX_ONE_SHARE", 30)             # whole-share mode: skip if 1 share costs more
LIMIT_PAD_PCT = _f("LIMIT_PAD_PCT", 0.5)            # whole-share buys: limit = ask + this %
REQUIRE_BROKER_QUOTE = os.environ.get("REQUIRE_BROKER_QUOTE", "1") == "1"
RECONCILE_MINUTES = _i("RECONCILE_MINUTES", 10)
MAX_SELL_ATTEMPTS = _i("MAX_SELL_ATTEMPTS", 3)      # per position per day, then hands-off + alert

WEBULL_APP_KEY = os.environ.get("WEBULL_APP_KEY", "")
WEBULL_APP_SECRET = os.environ.get("WEBULL_APP_SECRET", "")
WEBULL_ACCOUNT_ID = os.environ.get("WEBULL_ACCOUNT_ID", "")
WEBULL_REGION = os.environ.get("WEBULL_REGION", "us")
WEBULL_ENV = os.environ.get("WEBULL_ENV", "sandbox").lower()   # sandbox | prod
WEBULL_TOKEN_DIR = os.environ.get("WEBULL_TOKEN_DIR", str(BASE / "data" / "webull-token"))

# Loop timing (seconds)
POLL_SECONDS = _i("POLL_SECONDS", 90)
POLL_WORKERS = _i("POLL_WORKERS", 5)        # parallel eToro portfolio fetches
PRICE_SECONDS = _i("PRICE_SECONDS", 60)
SCOUT_HOURS = _i("SCOUT_HOURS", 24)
