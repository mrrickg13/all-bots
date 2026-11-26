# stock-copy-live: Form 4 → Webull runbook

This is the paper Form 4 bot with `WebullBroker` swapped in. The signal code hasn't changed. The paper bot in `/home/ubuntu/bot-hub/stocks/stock-copy` keeps running as the control.

## What's new
| File | What |
|---|---|
| `webull_client.py` | Thin wrapper on Webull's SDK. Handles balance (`settled_cash`), positions, quotes, place/lookup/cancel by `client_order_id`. The SDK's request-dump logging is silenced so keys never reach logs. |
| `broker.py` → `WebullBroker` | Same interface as `PaperBroker`. All rails live in `can_buy()`. Positions are written only from confirmed fills. Includes reconcile. |
| `webull_sandbox.py` | Stage-1 checks. Answers the fractional question and verifies the idempotency assumptions. |
| `paper_link.py` | `main.py seed` copies paper's Form 4 history in. `main.py compare` checks live decisions against paper (the stage-2 gate). |
| `tests/` | 47 tests against a fake Webull plus the real SDK classes. Run: `venv/bin/python -m unittest discover -s tests` |

**Order flow:** signal → rails (kill file, reconcile, balance, max open, buys/day, daily loss, Webull quote + drift, sizing, $500 exposure cap, settled cash) → `LIVE=0` logs "would buy" / `LIVE=1` sends a regular-hours DAY order → confirmed by polling → position at the real fill. An order still unfilled after the close is cancelled and marked `expired`.

**Sizing:** The API docs list `entrust_type=AMOUNT` + `total_cash_amount` for US stocks, so `$20` dollar-amount market buys should work. With `SIZING=auto`, a rejected amount order (for example, a stock that isn't fractional-eligible) retries as whole shares for that signal only: `floor(20/ask)`, minimum 1, limit at ask+0.5%, and skipped above `MAX_ONE_SHARE`.

**Exits:** The 15% stop is checked every 60 s. It is confirmed against Webull's quote so a bad Yahoo print can't sell, then a market sell goes out for the exact quantity Webull holds. The 30-day hold and **Sell all** go through the same path. A sell never exceeds the bot's own quantity. After 3 rejected sells in a day it stops retrying and logs an error.

**Restart safety:** `client_order_id = f4<tag>-<signal>-b` / `-s<n>`. `<tag>` is random per DB, so wiping `data/` can't collide with old ids. A send that times out is looked up by id and re-sent with the **same** id only if Webull doesn't have it, so Webull's duplicate-id refusal blocks any double buy.

**Reconcile:** Runs at startup and every 10 min. Orders still in flight are excluded. A mismatch stops new buys, shows a red banner and **stays latched** until you check the app and run `main.py reconcile`. It never trades to fix anything.

## Install (Pi)
```bash
scp stock-copy-live.tar.gz pi:~ && ssh pi
tar xzf stock-copy-live.tar.gz && cd stock-copy-live
./install-live.sh                 # venv + SDK, .env (sandbox, LIVE=0), seeds from paper DB, unit not started
nano .env                         # WEBULL_APP_KEY / WEBULL_APP_SECRET (sandbox key)
venv/bin/python main.py webull-check
```
Phone access: run `tailscale serve status`, pick a free HTTPS port (9445 if it's free), then `sudo tailscale serve --bg --https=9445 http://127.0.0.1:8094`.

## Stage 1: Sandbox
```bash
venv/bin/python webull_sandbox.py F      # market hours; all 7 checks should PASS
```
- Set `SIZING=` to what the report recommends (`amount` or `shares`).
- If check 5 or 6 fails, **stop**. Restart safety depends on them, and the duplicate/not-found text match in `broker.py` needs updating to Webull's real wording.
- Then set `LIVE=1` (still `WEBULL_ENV=sandbox`) and run `./install-live.sh --start` for 2 days.
- If sandbox quotes are simulated and the drift rail blocks every buy, set `MAX_PRICE_DRIFT_PCT=100` **for the sandbox only**. Put it back to 3 for stage 2.
- **Gate:** the dashboard shows reconcile ok and `reconcile_mismatches` stays 0: `sqlite3 data/stockcopy.db "select v from kv where k='reconcile_mismatches'"`.

## Stage 2: Dry run on the real account
- Apply for the live key (takes 1–2 business days). Open the Webull **cash** account.
- In `.env`: `WEBULL_ENV=prod`, `LIVE=0`, real key/secret.
- `venv/bin/python main.py webull-check`. The first run waits for you to **approve the token in the Webull app** (Menu → Messages → OpenAPI Notifications). The token is saved in `data/webull-token/`.
- Set `WEBULL_ACCOUNT_ID` to the cash account, then `sudo systemctl restart stock-copy-live`.
- Run for at least 5 trading days. Daily: `venv/bin/python main.py compare /home/ubuntu/bot-hub/stocks/stock-copy/data/stockcopy.db`.
- **Gate:** every row says `same`. The only allowed `diff`s are explained ones (a live rail fired as designed, or paper already held the ticker).

## Stage 3: Live, small
- Fund $500. Set `LIVE=1`, `MAX_BUYS_PER_DAY=2`, then restart.
- **Gate:** each fill matches Webull's order history (the dashboard shows the Webull order id), and P/L tracks paper within slippage.

## Stage 4: Live, full
- Set `MAX_BUYS_PER_DAY=5` and restart. Compare against paper weekly.

## Controls
| Do | Command |
|---|---|
| Stop new buys (stops + sells keep running) | `touch /home/ubuntu/bot-hub/stocks/stock-copy-live/data/STOP` (remove the file to resume) |
| Stop everything | `sudo systemctl stop stock-copy-live`. Positions stay in Webull; manage them in the app |
| Clear a reconcile mismatch | Fix it in the Webull app, then `venv/bin/python main.py reconcile` |
| Logs | `journalctl -u stock-copy-live -f` |

**Daily 2-minute check:** the badge says LIVE, reconcile ok, settled cash looks right, no red rows under Webull orders.

**Use a dedicated Webull account.** Anything you buy by hand in it shows up as a reconcile mismatch and stops the bot.

## Known limits
- Webull tokens go `INVALID` after 15 days without API calls. If the service is down that long, rerun `webull-check` and approve again.
- The daily-loss rail uses the worse of Webull's day P/L and the bot's own count (realized today + open P/L of positions bought today).
- Order status comes from polling every 60 s, not the gRPC event stream. That's simpler, and fine for 30-day holds.
