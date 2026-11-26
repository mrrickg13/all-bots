# ORB + FVG lab: QQQ

Clean days: 397 · train 2019-01-02 → 2019-12-03 (238 days) · held-out 2019-12-04 → 2020-07-14 (159 days)
Dropped days: early close (approx calendar): 3
Costs per side: 0.0 ticks + $0.01 + 1.0 bp slippage, $0.0 commission (also run at 2× slippage)
Variants tried on train: **24** · selected for held-out: 3 (need ≥30 train trades)

## Verdict
- **FAIL** — `or_minutes=30, breakout_tf=1, fvg_window=5, entry_mode=market, entry_timeout=5, stop_buffer_ticks=2, target=1.5R, small_stop_pct=0.08, chop_band=(30, 90)` · failed: expectancy >= +0.10R, positive at 2x slippage, profit factor >= 1.3, 100+ trades, positive in train and held-out, monthly t-stat >= 2
- **FAIL** — `or_minutes=30` · failed: expectancy >= +0.10R, positive at 2x slippage, profit factor >= 1.3, 100+ trades, positive in train and held-out, monthly t-stat >= 2
- **FAIL** — `entry_mode=market` · failed: expectancy >= +0.10R, positive at 2x slippage, profit factor >= 1.3, positive in train and held-out, monthly t-stat >= 2

Gate (held-out): expectancy ≥ +0.10R and > 0 at 2× slippage, PF ≥ 1.3, 100+ trades, positive in train and held-out, monthly t-stat ≥ 2, and holds on NQ.

## `or_minutes=30, breakout_tf=1, fvg_window=5, entry_mode=market, entry_timeout=5, stop_buffer_ticks=2, target=1.5R, small_stop_pct=0.08, chop_band=(30, 90)`

| period | trades | win | gross R | cost R | net exp R | PF | max DD R | lose streak | t (monthly) | trades/mo |
|---|---|---|---|---|---|---|---|---|---|---|
| train | 81 | 50.6% | +0.22 | 0.13 | **+0.08** | 1.15 | 8.1 | 8 | +0.52 | 6.8 |
| train 2× slip | 81 | 50.6% | +0.22 | 0.27 | **-0.05** | 0.92 | 9.6 | 8 | -0.29 | 6.8 |
| held-out | 48 | 41.7% | -0.05 | 0.12 | **-0.18** | 0.73 | 13.1 | 5 | -1.04 | 6.0 |
| held-out 2× slip | 48 | 41.7% | -0.05 | 0.25 | **-0.30** | 0.58 | 18.3 | 5 | -1.67 | 6.0 |
| Reddit (self-reported, no costs) | 131 | 53.5% | | | +0.46 | 1.81 | | | | |

Held-out exits: flat 6, stop 27, target 15
Held-out days: chop_filter 67, no_breakout 2, no_fvg 42, traded 48
Held-out months positive: 2/8

## `or_minutes=30`

| period | trades | win | gross R | cost R | net exp R | PF | max DD R | lose streak | t (monthly) | trades/mo |
|---|---|---|---|---|---|---|---|---|---|---|
| train | 52 | 48.1% | +0.40 | 0.47 | **-0.06** | 0.92 | 9.9 | 5 | -0.33 | 4.3 |
| train 2× slip | 52 | 46.2% | +0.40 | 0.93 | **-0.53** | 0.47 | 30.8 | 5 | -2.36 | 4.3 |
| held-out | 39 | 20.5% | -0.37 | 0.43 | **-0.80** | 0.29 | 33.9 | 10 | -2.25 | 4.9 |
| held-out 2× slip | 39 | 20.5% | -0.37 | 0.86 | **-1.23** | 0.16 | 49.3 | 10 | -2.90 | 4.9 |
| Reddit (self-reported, no costs) | 131 | 53.5% | | | +0.46 | 1.81 | | | | |

Held-out exits: stop 31, target 7, target_gap 1
Held-out days: limit_not_filled 74, no_breakout 6, no_fvg 40, traded 39
Held-out months positive: 2/8

## `entry_mode=market`

| period | trades | win | gross R | cost R | net exp R | PF | max DD R | lose streak | t (monthly) | trades/mo |
|---|---|---|---|---|---|---|---|---|---|---|
| train | 173 | 49.7% | +0.06 | 0.14 | **-0.07** | 0.86 | 17.6 | 7 | -1.17 | 14.4 |
| train 2× slip | 173 | 49.7% | +0.06 | 0.27 | **-0.21** | 0.66 | 38.6 | 7 | -3.16 | 14.4 |
| held-out | 120 | 48.3% | -0.04 | 0.12 | **-0.16** | 0.72 | 19.4 | 5 | -2.92 | 15.0 |
| held-out 2× slip | 120 | 48.3% | -0.04 | 0.25 | **-0.28** | 0.56 | 34.2 | 5 | -4.89 | 15.0 |
| Reddit (self-reported, no costs) | 131 | 53.5% | | | +0.46 | 1.81 | | | | |

Held-out exits: flat 7, stop 61, target 52
Held-out days: no_breakout 1, no_fvg 38, traded 120
Held-out months positive: 1/8

## Every variant tried (train only)

| # | stage | change from default | trades | win | net exp R | 2× slip exp R | PF |
|---|---|---|---|---|---|---|---|
| 1 | one-at-a-time | default | 68 | 32.4% | -0.57 | -1.03 | 0.44 |
| 2 | one-at-a-time | or_minutes=5 | 75 | 32.0% | -0.53 | -0.99 | 0.48 |
| 3 | one-at-a-time | or_minutes=30 | 52 | 48.1% | -0.06 | -0.53 | 0.92 |
| 4 | one-at-a-time | breakout_tf=1 | 59 | 32.2% | -0.53 | -0.96 | 0.46 |
| 5 | one-at-a-time | fvg_window=5 | 57 | 33.3% | -0.55 | -1.03 | 0.45 |
| 6 | one-at-a-time | fvg_window=20 | 83 | 27.7% | -0.72 | -1.21 | 0.35 |
| 7 | one-at-a-time | disp_atr=0.5 | 98 | 29.6% | -0.65 | -1.17 | 0.39 |
| 8 | one-at-a-time | disp_atr=1.5 | 36 | 27.8% | -0.72 | -1.16 | 0.33 |
| 9 | one-at-a-time | entry_mode=market | 173 | 49.7% | -0.07 | -0.21 | 0.86 |
| 10 | one-at-a-time | entry_timeout=5 | 49 | 30.6% | -0.56 | -1.00 | 0.44 |
| 11 | one-at-a-time | stop_buffer_ticks=0 | 68 | 30.9% | -0.63 | -1.12 | 0.40 |
| 12 | one-at-a-time | stop_buffer_ticks=2 | 68 | 32.4% | -0.54 | -0.98 | 0.45 |
| 13 | one-at-a-time | target=1R | 68 | 41.2% | -0.61 | -1.08 | 0.31 |
| 14 | one-at-a-time | target=1.5R | 68 | 36.8% | -0.54 | -1.00 | 0.43 |
| 15 | one-at-a-time | target=2R | 68 | 29.4% | -0.58 | -1.05 | 0.44 |
| 16 | one-at-a-time | small_stop_pct=0.08 | 68 | 36.8% | -0.51 | -0.97 | 0.47 |
| 17 | one-at-a-time | small_stop_pct=0.16 | 68 | 29.4% | -0.58 | -1.05 | 0.44 |
| 18 | one-at-a-time | last_entry=10:30, flat_by=11:00 | 66 | 31.8% | -0.58 | -1.03 | 0.43 |
| 19 | one-at-a-time | last_entry=12:00, flat_by=12:30 | 69 | 31.9% | -0.58 | -1.05 | 0.43 |
| 20 | one-at-a-time | chop_band=(20, 80) | 37 | 32.4% | -0.55 | -1.04 | 0.47 |
| 21 | one-at-a-time | chop_band=(30, 90) | 33 | 33.3% | -0.49 | -0.99 | 0.52 |
| 22 | one-at-a-time | bias=prior_close | 68 | 32.4% | -0.57 | -1.03 | 0.44 |
| 23 | one-at-a-time | bias=sma20 | 26 | 38.5% | -0.35 | -0.81 | 0.62 |
| 24 | combined best | or_minutes=30, breakout_tf=1, fvg_window=5, entry_mode=market, entry_timeout=5, stop_buffer_ticks=2, target=1.5R, small_stop_pct=0.08, chop_band=(30, 90) | 81 | 50.6% | +0.08 | -0.05 | 1.15 |

Defaults: or_minutes=15, breakout_tf=5, fvg_window=10, disp_atr=1.0, entry_mode=limit, entry_timeout=10, stop_buffer_ticks=1, target=his, small_stop_pct=0.12, last_entry=11:00, flat_by=11:30, chop_band=None, bias=off

Notes: one trade a day max, first breakout only; a limit fills only on a trade-through; target not credited on the limit's fill bar; stop wins same-bar ties; market entries fill at the next bar's open; QQQ stops/targets use % of price so they map to NQ.