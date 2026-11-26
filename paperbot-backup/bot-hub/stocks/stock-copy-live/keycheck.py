"""Check which Webull host accepts the key in .env. Prints no secrets.

  cd /home/ubuntu/bot-hub/stocks/stock-copy-live && venv/bin/python keycheck.py          # tries prod, then sandbox
  venv/bin/python keycheck.py prod                                       # just one
"""
import logging
import sys
import tempfile
from datetime import datetime, timezone

import config  # loads .env from this folder
from webull.core.client import ApiClient
from webull.core.exception.exceptions import ClientException, ServerException
from webull.trade.trade_client import TradeClient

for name in ("webull", "webull.core", "webull.trade"):   # SDK error logs dump signed headers
    logging.getLogger(name).setLevel(logging.CRITICAL + 1)

HOSTS = {"prod": "api.webull.com", "sandbox": "api.sandbox.webull.com"}


def mask(s):
    return f"{s[:4]}…{s[-4:]} (len {len(s)})" if len(s) > 8 else f"(len {len(s)})"


key, secret = config.WEBULL_APP_KEY, config.WEBULL_APP_SECRET
print(f"WEBULL_ENV={config.WEBULL_ENV}  region={config.WEBULL_REGION}")
JUNK = " \t\"'"
for label, v in (("key   ", key), ("secret", secret)):
    print(label, mask(v), "  <-- has spaces/quotes" if v != v.strip(JUNK) else "")
print(f"Pi clock (UTC): {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}  - compare with real UTC time\n")
if not key or not secret:
    sys.exit("WEBULL_APP_KEY / WEBULL_APP_SECRET empty - check the variable names in .env")

for env in (sys.argv[1:] or ["prod", "sandbox"]):
    api = ApiClient(key, secret, config.WEBULL_REGION)
    api._stream_logger_set = api._file_logger_set = True
    api.add_endpoint(config.WEBULL_REGION, HOSTS[env])
    # prod uses the bot's token dir; sandbox a throwaway one so the two never mix
    api.set_token_dir(config.WEBULL_TOKEN_DIR if env == "prod" else tempfile.mkdtemp())
    print(f"--- {env} ({HOSTS[env]})")
    if env == "prod":
        print("    if 2FA is on: approve the token in the Webull app now (Menu > Messages > OpenAPI Notifications)")
    try:
        trade = TradeClient(api)
        res = trade.account_v2.get_account_list()
        accts = res.json()
        print(f"    OK - HTTP {res.status_code}")
        for a in accts if isinstance(accts, list) else [accts]:
            print("    ", {k: a.get(k) for k in ("account_id", "account_type", "account_class", "account_label") if k in a})
    except ServerException as e:
        print(f"    FAIL - HTTP {e.get_http_status()}  code={e.get_error_code()}  msg={e.get_error_msg()}")
    except ClientException as e:
        print(f"    FAIL - {e.get_error_code()}: {e.get_error_msg()}")
    print()
