# Copy test: copying each trader's Coinbase-listed trades, last 30 days

Each trade is rebuilt from the trader's fills (open to flat) on coins with a Coinbase US perp contract and scored as a copy: return on position value after $0.20 per contract per side and 5 bps slippage. Contracts from Coinbase (live). Run 2026-10-07 19:25 UTC.

| Trader | Trades (per week) | Per trade: mean / median | Winners | Sum of trades | Longs / shorts (mean) | Their profit: Coinbase-listed / other / stocks | Flags |
|---|---|---|---|---|---|---|---|
| 4 | 13 (3.1) | +4.7% / +0.4% | 8/13 | +61.5% | +6.2% (10) / -0.1% (3) | $188k / $489k / $30k | most profit on coins Coinbase doesn’t list; depends on 1–2 big wins; shorts lose |
| 3-perps | 26 (6.1) | +2.1% / +0.6% | 18/26 | +53.9% | +2.1% (26) / - (0) | $241k / $80k / $0k | - |
| 6 | 6 (1.8) | +5.9% / +3.3% | 6/6 | +35.2% | +5.9% (6) / - (0) | $644k / $62k / $0k | few trades; depends on 1–2 big wins |
| 1 | 16 (3.8) | -0.9% / -0.0% | 7/16 | -14.7% | +3.2% (7) / -4.1% (9) | $112k / $294k / $22k | median trade loses after costs; most profit on coins Coinbase doesn’t list; shorts lose |

"Sum of trades" adds up the per-trade returns: what one equal-sized copy of every trade would have made. "Their profit" is what they realized in the window, by where it could be copied.

## Delay and joining late (same trades in each row)
Late = each fill copied at the close of the 5-minute bar it happened in (0–5 minutes late). Joined halfway = entering at the midpoint of trades held over an hour, then following their fills. Hyperliquid keeps about 17 days of 5-minute bars, so older trades are left out of this table.

| Trader | Trades | At their prices | 0–5 min late | Trades | From their entry | Joined halfway |
|---|---|---|---|---|---|---|
| 6 | 6 | +5.9% | +6.3% | 6 | +5.9% | +5.2% |
| 4 | 6 | +0.1% | +0.2% | 6 | +0.1% | +0.0% |
| 3-perps | 14 | +0.0% | -0.1% | 13 | +1.9% | +1.0% |
| 1 | 11 | +1.9% | +2.1% | 10 | +1.6% | -0.3% |

## Per trader

### 6 (0x3e470a0bf8460c3a8320327cf5db7deed3a3aaf6)
Account $870k. Fills cover 23 days (no earlier trades in the window). Open P&L now: $225k on Coinbase-listed coins, -$55k on others. Book net long +100.0%, Coinbase-listed part +100.0%.
Median hold 9.4h. Trades, biggest first: NEAR long +15.0% (5h), NEAR long +11.2% (14h), NEAR long +3.5% (5h), NEAR long +3.1% (2h), SOL long +1.5% (74h), NEAR long +0.9% (20h)

### 4 (0x63d417a577b50c96f4f09148d4e4d70950db0522)
Account $1.6M. Fills cover 30 days. Open P&L now: -$56k on Coinbase-listed coins, -$35k on others. Book net long +70.9%, Coinbase-listed part +74.6%.
Median hold 80.9h. Trades, biggest first: ENA long +30.2% (123h), LTC long +20.3% (278h), LTC long +6.4% (47h), ZEC long +5.7% (11h), NEAR long -3.6% (89h), XRP long +3.3% (154h), BTC long +3.1% (167h), ETH long -2.4% (71h), BTC long -1.7% (21h), XRP long +0.4% (16h), ETH short -0.3% (145h), ZEC short -0.2% (15h)

### 3-perps (0x98e073b579fd483eac8f10d5bd0b32c8c3bbd7e0)
Account $133k. Fills cover 30 days. Open P&L now: $0k on Coinbase-listed coins, -$53k on others. Book net long +100.0%, Coinbase-listed part -.
Median hold 8.8h. Trades, biggest first: NEAR long +20.9% (147h), NEAR long +9.7% (47h), ETH long +7.0% (78h), ZEC long +3.9% (1h), ZEC long +3.2% (84h), HYPE long +2.5% (10h), HYPE long +2.4% (56h), HYPE long +1.5% (43h), NEAR long -1.5% (2h), ETH long +1.4% (26h), ZEC long +1.2% (8h), ENA long +1.1% (4h)

### 1 (0xa5fd942d4badbab4fe84a9e10f565dd40d5f15ff)
Account $1.7M. Fills cover 30 days. Open P&L now: -$23k on Coinbase-listed coins, $222k on others. Book net long +67.7%, Coinbase-listed part +73.2%.
Median hold 40.2h. Trades, biggest first: NEAR short -36.9% (122h), LTC long +15.3% (83h), NEAR long +6.3% (48h), NEAR short +5.4% (1h), LTC long -5.0% (53h), XRP short -4.0% (11h), ETH long +2.3% (171h), ETH short -2.0% (0h), LTC long +2.0% (33h), ETH long +1.7% (94h), BTC short +1.2% (4h), BTC short -0.6% (16h)

## Reading this
- Good fit: 10+ trades, positive median, profit mostly on Coinbase-listed coins, and not all from one or two trades.
- A big gap between "From their entry" and "Joined halfway" means the edge is in their entries: keep the join budget small for them.
- One month is a small sample, and a rising market flatters longs. Rerun monthly and compare.
