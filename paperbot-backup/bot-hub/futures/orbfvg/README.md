# ORB + FVG lab (Phase 1 backtest)

Mechanical test of the 15-min opening-range breakout + 1-min fair-value-gap setup.
QQQ on Alpaca first (free), NQ/MNQ on Databento later. No service, no port: it's a
batch job that writes a report to `reports/`.

## Commands (from ~/bot-hub/futures/orbfvg)

    .venv/bin/python -m orbfvg demo                      # synthetic random walk, no key needed
    .venv/bin/python -m orbfvg fetch --symbols QQQ SPY   # cache 1-min bars 2016 → now
    .venv/bin/python -m orbfvg backtest --symbol QQQ --cross SPY
    .venv/bin/python -m pytest -q

Cache: `data/bars.sqlite` (finished months are never re-downloaded).
Reports: `reports/lab-QQQ-<time>.md` (paste this) and `.json` (everything, incl. held-out trades).

## Method

- Strategy is a pure function (`orbfvg/strategy.py: evaluate`): one day's closed bars in,
  a decision out. The Phase 2 paper bot will call the same function.
- 24 variants max: defaults, each grid parameter moved one at a time (22), plus one
  "combined best" built from train results only.
- First 60% of days = train, last 40% = held-out. Top 3 by train expectancy (≥100 train
  trades) run once on held-out. Every variant tried is listed in the report.
- Gate is checked automatically, except "holds on NQ", which needs the Databento run.

## Fill and cost assumptions

- Limit fills need a trade-through; target not credited on the limit's fill bar.
- Stop wins when stop and target sit in one bar; gaps past the stop exit at the open.
- Market entries fill at the next bar's open. Open trades exit at the 11:29 bar's close.
- QQQ/SPY: 1 cent + 1 bp slippage per side. Every variant also runs at 2× slippage.
- First breakout only, one trade a day.
