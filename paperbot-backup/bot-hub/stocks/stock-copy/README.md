# stock-copy

Paper bot with two signal sources feeding one simulated account. Python 3 stdlib only, no pip installs.
- **eToro:** copies the US stock/ETF buys of top-ranked eToro investors.
- **SEC Form 4:** buys when company insiders make open-market purchases. No keys needed.

Each source runs on its own, so if eToro auth fails, insider signals keep trading.

**How it works**
1. **Scout** (daily) pulls eToro rankings and filters on risk score, drawdown, trade count, recent activity, and how much of each book is in US equities. It keeps the top 10.
2. **Copier** (every 90s) diffs each watched trader's live portfolio.
   - New long position: buys $100.
   - Trader closes it: sells the copy.
   - A trader's existing positions at first sight are baselined, not copied.
   - Shorts, non-US listings, and positions over 2x leverage are skipped.
3. **Paper broker** fills at the latest price during regular hours (9:30–4:00 ET) and queues orders otherwise. A 15% hard stop applies to each position.
4. **Dashboard** at `http://<pi>:8090` refreshes every 30s.

## SEC Form 4 insider signals
The bot polls EDGAR's live Form 4 feed every 3 minutes and records **open-market purchases** (code P) of $3+ stocks. It skips sales, option exercises, grants, and 10b5-1 plan buys. It buys $100 when either of these happens:
- **Cluster:** 2+ different insiders each buy $25k+ of the same stock within 7 days.
- **Big buy:** a CEO, CFO, President, or Chair buys $250k+ alone.

Exits come after 30 days or at the 15% stop. A ticker isn't re-bought for 30 days. Set `SEC_USER_AGENT` in `.env` (SEC requires a contact email), then:
```bash
python3 main.py sec-check     # verify SEC access
python3 main.py backfill 7    # optional: load last 7 days so clusters have history (~10-20 min)
```

## Install on the Pi
```bash
scp stock-copy.tar.gz pi:~ && ssh pi
tar xzf stock-copy.tar.gz && cd stock-copy
./install.sh          # creates .env with MOCK=1, installs + starts the service
```
It starts in **mock mode** so you can see the dashboard and trade flow right away.

## Switch to real eToro data
```bash
nano .env                 # ETORO_API_KEY = Public Key, ETORO_USER_KEY = Private key, MOCK=0
python3 main.py check     # should print {'ok': True}
rm data/stockcopy.db      # drop mock trades
sudo systemctl restart stock-copy
```

## Still getting 401?
`check` goes through eToro's gateway. A 401 there means the key pair itself was rejected, which happens before the IP whitelist or account permissions are checked. Things to try:
- Make sure the two keys aren't swapped.
- Generate a key with **no IP whitelist**.
- Confirm KYC is complete on your account.

## Commands
```bash
python3 main.py check | sec-check | backfill [days] | scout | run
journalctl -u stock-copy -f
python3 report.py [--csv]       # results summary to paste into chat (vs QQQ, by trader, exposure)
python3 holdtimes.py            # how long watched traders hold positions
```

## Risk caps and benchmark
- `MAX_SYMBOL_TOTAL` (2): at most this many open positions in one stock, across all traders.
- `MAX_GROUP_PCT` (35): a buy is skipped if its industry would exceed this % of equity.
  Industry comes from the company's SEC SIC code (needs `SEC_USER_AGENT` even for the eToro bot);
  chips/hardware and software/internet are grouped. Cached in `data/groups.json`.
- `BENCH` (QQQ): every entry and exit records the benchmark price, so the dashboard and
  `report.py` show each trade's and trader's return *minus* the market over the same days.
- The service has a systemd watchdog (`WatchdogSec=1200`): if the loop stops checking in
  for 20 min it is restarted. No cron restart needed.

## Later: Webull
`broker.py` exposes `submit / process / mark`. A `WebullBroker` with the same interface can replace `PaperBroker` once the Webull sandbox key is in place.
