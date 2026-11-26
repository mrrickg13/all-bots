# orb-fvg-bot

A paper-trading bot for the 15-minute ORB + 1-minute FVG setup on NQ/MNQ. Backtests and live paper trading run through the same engine (`orbfvg/engine.py`).

## Rules as coded
| Step | Rule | Config |
|---|---|---|
| Opening range | High/low of 09:30–09:45 ET | `or_start`, `or_minutes` |
| Breakout | A candle **closes** outside the OR. A wick through doesn't count. A close back inside the range cancels the breakout. | `breakout_tf_min`, `breakout_buffer_pts`, `reset_on_reentry` |
| Trigger | A 3-candle 1m FVG in the breakout direction within N bars of the breakout. The middle candle has to be a displacement candle (body ≥ 1.2× average). | `fvg_window_bars`, `min_gap_pts`, `displacement_mult` |
| Entry | Market at the close of the FVG candle, or a limit order at the near edge of the gap | `entry_mode: close / retrace` |
| Stop | Beyond FVG candle 1 plus a buffer. Never widened. Setups with stops wider than `max_risk_pts` are skipped. | `stop_buffer_ticks`, `max_risk_pts` |
| Target | 1R, or 2R when the stop is under 30 pts | `base_r`, `extended_r`, `extended_if_risk_under` |
| HTF bias | Optional: trade only with the prior RTH close or with session VWAP | `htf_bias` |
| Day limits | Max 2 trades, stop after a win, stop at −2R, no entries after 11:00, flat by 15:55 | — |

The fill model is conservative. If a bar hits both the stop and the target, it counts as a stop. Stops and market fills pay 1 tick of slippage, and commission is included.

## Use
```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
pytest -q                                   # rule tests

# 1) Backtest on your own 1m history (any OHLCV CSV: TradingView/Databento/NinjaTrader export)
python run.py backtest --csv data/nq_1m.csv --tz America/New_York --from 2025-01-01
python run.py sweep    --csv data/nq_1m.csv --tz America/New_York   # entry mode / 1m vs 5m close / bias / 1R vs 2R

# 2) Live paper trading
python run.py paper          # journals to data/trades.db + events.jsonl, writes data/status.json for the hub
python run.py stats
```
On the Pi: `sudo cp orb-fvg-bot.service /etc/systemd/system/ && sudo systemctl enable --now orb-fvg-bot`. The hub can read `data/status.json`.

## Caveats
- **The yfinance feed is delayed about 10 minutes.** The bot handles that correctly and only triggers on bars that have closed, but your paper fills land about 10 minutes after the real ones. Use it to validate the logic. Swap in a real-time feed (Databento, Tradovate, or IBKR) before you trust the live stats. Any new feed only needs a `stream()` method that yields `Bar`s.
- The bot works from 1m bars, so hold times are estimates (a stop or target hit is assumed to happen mid-bar). The 72-second holds in the original post are close to this resolution.
- The trader's discretion about "liquidity" and "chop weeks" isn't coded. The bias filter and the sweep are the first approximations of it.
