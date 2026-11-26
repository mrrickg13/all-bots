# SwingRank Crypto

Ranks the coins you can trade as Coinbase perps, the same way stock SwingRank ranks stocks:
raw factor → 0–100 percentile across the universe → weighted pillars → total score.
Data comes from Hyperliquid's free public API. No keys.

## Commands
```bash
.venv/bin/python -m swingrank_crypto rank                  # today's ranking -> out/rank.json + table
.venv/bin/python -m swingrank_crypto backtest              # grade every factor (7-day forward returns)
.venv/bin/python -m swingrank_crypto backtest --target fwd_14d --no-refresh
```
Edit `weights/crypto.yaml` to change weights. The next `rank` run picks them up.

## Universe
Read from the perps bot's `~/bot-hub/crypto/paper-bot-perps/state.json` (`cbCoins`), so it follows Coinbase's live
contract list. Index and gold contracts are excluded. Coinbase names are mapped to Hyperliquid names
(ZCASH→ZEC, 1000PEPE→kPEPE, 1000SHIB→kSHIB).

## Pillars and factors
| Pillar | Factors | Better when |
|---|---|---|
| risk | 30d volatility, distance from 90d high | calmer, nearer the high |
| momentum | 7d / 30d / 90d return, 30d return vs BTC | higher |
| trend | distance from EMA50, EMA20 vs EMA50, distance from 200d SMA | higher |
| smart_money | watched wallets' net long/short on the coin, right now | more net long |
| volume | 7d vs 30d dollar volume | higher |
| crowding | 7-day average funding | lower (longs less crowded) |

## Output (`out/rank.json`)
`{asof, generated, weights, coins: {COIN: {rank, score, <pillars>, p_<factor>..., price, wallets_n}}}`.
The Rick bot's decision layer reads this file.

## What the backtest found (v0.1, Nov 2026)
Weekly, 23 coins, June 2024 – Oct 2026. 2026 was held out.
- **Risk** was the only pillar that worked in both periods (rank IC +0.11 train, +0.06 held-out).
- **Momentum, trend, crowding and volume** were about zero before 2026, then slightly negative in 2026.
- **Total score:** top-5 coins beat the average in training (+1.8% vs +0.9% per week), but not in 2026.
- **Smart money** (watched wallets net long), Jun–Oct 2026: weak positive (IC +0.08, t 1.1), only 21 weeks.
- **As a filter on copy trades:** no consistent edge. Copied longs did better on *volatile*, low-risk-score coins.

Treat the ranking as context to log and study, not as a buy signal, until the shadow data says otherwise.
