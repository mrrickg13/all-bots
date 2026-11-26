# SwingRank

SwingRank is a multi-factor stock ranker for 1–8 week swing trades. It scores about 1,500 liquid US stocks on 21 factors grouped into 8 pillars. You set the weights in one YAML file, and every score comes with a breakdown of exactly why it ranks where it does.

```
nightly job ──► raw factor snapshot (SQLite, point-in-time)
                        │
dashboard / CLI ──► score with *current* weights/swing.yaml ──► ranking + breakdown
```

Raw values are saved separately from weights, so changing a weight re-ranks instantly with no data refetch. Every past snapshot is kept, which is what the v2 learning loop (factor IC report) will grade.

## How a score is built

1. Each factor's raw value becomes a 0–100 **percentile within its sector**. Sectors with fewer than 8 names fall back to the whole universe. Factors where lower is better (volatility, drawdown, EV/EBITDA) are inverted.
2. The **pillar score** is the weighted average of that pillar's factors that have data.
3. The **total score** is the weighted average of the pillars that have data.
4. **Missing data never counts as zero.** Its weight is redistributed to the factors that do have data. `coverage` shows how much of the nominal weight was actually backed by data, and tickers below `min_coverage` are left unranked.
5. **Contribution** is `effective weight × (percentile − 50)`. The contributions for a ticker always add up to `total − 50`, so the breakdown is exact.

## Data sources (all free)

| Source | Factors |
|---|---|
| yfinance prices | ret_1m, ret_3m, rs_vs_spy, above_50_200dma, rsi_14, volatility_60d, max_drawdown_90d |
| yfinance info | roe, gross/operating margin, revenue/EPS growth, fcf_yield, ev_ebitda, inst_ownership |
| yfinance analyst data | eps_est_change_30d, earnings_surprise |
| OpenInsider (30 days, open-market P/S) | insider_cluster_30d, insider_net_buy_usd |
| ApeWisdom | reddit_buzz_chg |
| Finnhub (optional key) | news_score_7d (headline tone) |
| Disclosed Capitol (key, ~$6/mo) | congress_net_buyers_30d, congress_net_buy_usd_30d, congress_leader_net_buyers_30d (by disclosure date) |
| X API pay-per-use (bearer token) | elite_mentions_7d — traders in `weights/x_accounts.yaml` posting the $cashtag |

`python -m swingrank congress` and `python -m swingrank x check|sync` test those sources without a full run.

If a source fails on a given night, its factors are treated as missing for that run, not as zero. The run notes on the dashboard say which source failed.

## Install on the Pi

```bash
cd ~ && git clone <your repo> swingrank   # or copy the folder
cd swingrank
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                      # add FINNHUB_API_KEY if you want news
python -m pytest -q                       # scoring math tests
python -m swingrank run --limit 60        # quick smoke test against live data
python -m swingrank top
```

The first full run takes roughly 30–60 minutes on a Pi 4. Most of that is per-ticker fundamentals, plus about 27 minutes of Finnhub rate limiting if news is on.

### Services

```bash
sudo cp deploy/*.service deploy/*.timer /etc/systemd/system/
# edit User/paths in the unit files if not /home/pi/swingrank
sudo systemctl daemon-reload
sudo systemctl enable --now swingrank-web swingrank-nightly.timer
sudo systemctl start swingrank-nightly      # first run now; follow with: journalctl -fu swingrank-nightly
```

### Phone access over Tailscale

The web service listens on `127.0.0.1:8090`. Expose it on its own HTTPS port so it doesn't collide with the stock-copy dashboard:

```bash
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8090
```

Then open `https://<pi-name>.<tailnet>.ts.net:8443`.

## CLI

```bash
python -m swingrank run [--demo] [--limit N]   # fetch and save a snapshot
python -m swingrank top -n 25 [--sector Technology]
python -m swingrank explain NVDA               # factor-by-factor breakdown
python -m swingrank check                      # validate weights YAML
python -m swingrank serve --port 8090
```

Tracking and research (v2):

```bash
python -m swingrank backfill        # one-time: ~2y of bars + price-only factor history (5-15 min on a Pi)
python -m swingrank research        # factor ICs, timing studies, paper portfolios -> data/research.json
python -m swingrank notify          # push tonight's summary to ntfy (NTFY_TOPIC in .env)
python -m swingrank nightly         # run + research + notify — what the timer calls
python -m swingrank lab             # ~70 entry/exit/market-filter combos, walk-forward validated
python -m swingrank backfill --from-db   # rebuild price history from saved bars after new factors are added
```

Paper-portfolio rule sets live in `weights/strategies.yaml`; dashboard pages: Tracker, Research.

JSON is available at `/api/rankings?limit=100` and `/api/ticker/NVDA`, so the stock-copy bot can consume rankings.

## Tuning weights

Edit `weights/swing.yaml` and refresh the page.

- Weights are relative and get rescaled automatically.
- Set a weight to `0` to turn something off.
- To move a factor between pillars, cut and paste it.
- To flip a factor's direction (for example, to test RSI as mean reversion), add it to `flip:`.
- For a second profile, copy the file and point at it with `SWINGRANK_WEIGHTS=weights/position.yaml`.

The Δ column compares today's rank with the previous snapshot using the same current weights, so it shows real movement rather than the effect of your weight edits.

## Adding a factor

1. Add a `FactorDef` to `REGISTRY` in `swingrank/factors.py`.
2. Compute it in a `compute_*` function, or in a new provider under `swingrank/providers/`, then join it in `pipeline.assemble`.
3. List it under a pillar in the YAML.

## Roadmap

- **v2:** forward-return join on the saved snapshots, plus an IC report per factor and per pillar (5/20/60-day). Weight sliders in the dashboard that write back to the YAML.
- **v2:** swap the OpenInsider scrape for your `insider_edgar.py` and add 13F change from `whale_tracker.py`.
- **v3:** an optional LLM bull/bear debate on the top 10, plus a position-trading profile.


## Earnings calendar and analyst actions (added 2026-10-26)

* `days_to_earnings` — business days to the next report, from Yahoo's scheduled dates. Shown as a red
  **E*n*** chip on the rankings (≤ 10 days), in `top`, `explain`, the stock page and the ntfy push.
  Not scored. Paper rules: `avoid_earnings: N` (entry) and `exit_before_earnings: N` (exit).
  History note: past days use the date the report actually happened, which was almost always
  announced weeks ahead, so the look-ahead is small.
* `analyst_net_30d` — upgrades + price-target raises minus downgrades + cuts over 30 days (Yahoo
  `upgrades_downgrades`, dated, so it backfills honestly). Sits in the revisions pillar at weight 0
  until research shows it predicts.
* One-time: `python -m swingrank backfill-events --skip-insider` (≈ 25–40 min), then research + lab.
  Nightly refresh adds ~10–20 min; turn analyst off with `SWINGRANK_ANALYST_NIGHTLY=0`.

## CAN SLIM (William O'Neil, *How to Make Money in Stocks*) — added 2026-10-26

The book's rules, turned into things SwingRank can measure and the lab can test:

| Letter | Book rule | SwingRank |
|---|---|---|
| C | Latest quarter EPS up 25%+ YoY, accelerating | `eps_q_yoy`, `eps_q_yoy_prev`, `eps_accel` (from the saved earnings history, point-in-time) |
| A | Annual EPS growth 25%+, ROE 17%+ | `eps_ttm_yoy`, `eps_growth_yoy`, `roe` |
| N | Buy at a new high off a sound base, ≤ 5% past the pivot | `pivot_dist`, `base_weeks`, `base_depth`, `prior_uptrend` (closes only, no handle detection) |
| S | Volume ≥ 50% above normal on the breakout; accumulation | `volume_surge`, `ud_vol_ratio` |
| L | RS rating 80+; buy leaders, not laggards | `rs_rating` (IBD-style weighting, 1–99 across the universe) |
| I | Some institutional sponsorship, not over-owned | `inst_ownership` 10–95% |
| M | Distribution days / follow-through days | `swingrank/market.py` on SPY; `regime: ftd` in strategies |

Sell rules (paper + lab): −8% stop, +20% target, hold 8 weeks if +20% comes within 3 weeks,
stop to −3% once up 15%, sell when RS < 70, on a 30% climax run, 70%+ above the 200-day,
or when a position has done nothing in 13 weeks.

Where it shows: CAN SLIM checklist on each stock page and in `explain`; `BO` chip = at a buy
point today; market status in the dashboard header and the push; `top --canslim 5` and
`top --breakouts`; `top --weights canslim` ranks with the book's emphasis (weights/canslim.yaml).
Research adds a market-direction study, and the lab adds 3 entries, the `oneil` exit and the
`mrule` regime. `python -m swingrank lab --list` shows everything; `--entries/--exits/--regimes`
run a subset.

Setup after upgrading: `backfill --from-db` (new price factors), `backfill-events --skip-insider`
(two more years of quarterly EPS), then `research` and `lab`.

## Survivorship check — added 2026-10-26

`python -m swingrank survivorship` re-tests the key setups (deep oversold, laggard bounce, breakout,
RS leader) on the S&P 500 **as it was on each day** (point-in-time members from
github.com/fja05680/sp500), against today's members, and against today's MidCap 400 / SmallCap 600.
It pulls Yahoo history for former members where it still exists and lists the ones with none
(acquired / delisted). The gap between "survivors" and "point-in-time" is how much the current
backtests flatter each setup. Output: data/survivorship.json. `--refresh` re-downloads.

## Research universe — added 2026-10-26

`universe.research` in the weights file decides what research, paper portfolios and the lab trade
and benchmark against: `pit500` (default now — the S&P 500 as it was on each day, average stock
built the same way), `sp500` (today's 500) or `all` (today's ~1,500). Override per run with
`research --universe all` / `lab --universe all`. If the membership download fails, it falls
back to `all` and says so. The live rankings page still ranks all ~1,500.

Research now ends with an "Is the edge real?" check for deep oversold (with and without
earnings ahead) and big earnings beats: by quarter, calm vs stressed market, without the
busiest month, and a t-stat that counts each week once.

## Trace a move backwards — added 2026-10-26

`python -m swingrank trace HAS GHC AWR ...` finds each stock's run in the last ~month (lowest
close before the highest close), lists everything SwingRank saw from 20 trading days before the
run through its peak (earnings, analyst actions, insider/congress buys, X posts, price setups,
rank changes with today's weights), then gives each signal's base rate over the past year:
how often it led to +15% within 20 days anywhere in the universe, vs a random stock-day.
`--days 44` widens the window; `--no-ranks` skips the slower rank rescoring.

## Signal stacking — added 2026-10-26

`python -m swingrank combos` tests every single signal, pair and triple (earnings beats/misses,
analyst actions, insider/congress buys, X posts, price setups, plus uptrend / RS states). Signals
count together if they fire within 5 trading days. Ranked on the first 60% of ~2 years, checked on
the last 40%. ✓ = held-out lift ≥ 1.3× on +15%-in-20-days AND beat the average stock. Output:
data/combos.json. `--max-size 2` is faster; `--universe all` includes mid/small caps.

## Falling knife or bounce — added 2026-10-26

`python -m swingrank knives` splits every deep-oversold event by what was known that day (news:
earnings miss / beat / downgrade; earnings ahead; depth; RSI; speed; trend; distance from high;
prior RS; volume; gaps; sector-wide vs alone; market stress; volatility; insider buying) and
compares 20-day excess return and "knife rate" (fell another 10%+ after entry) on both halves of
history. ✓ = the same bucket was best in both halves.

New entry options for any strategy: `sort_by` / `sort_ascending` (e.g. most oversold first),
`max_new_per_day`; new regime `stress` (buy only while SPY is 10%+ off its high). New strategies
`oversold_v2` and `oversold_v2_stress`; lab adds `oversold_v2`, `hold27_nostop`, `stress`.


## Pre-earnings expectations — added 2026-10-27 (experiment)

For every stock reporting within 14 business days, nightly (and on demand with
`python -m swingrank expect TICKER …`):

* data: current-quarter estimate changes (7/30 days), analyst actions (14 days), beat history
  (last 8 reports), the move options price in vs the stock's usual earnings move;
* crowd: Google News + Yahoo headlines, StockTwits (with users' bullish/bearish tags), Reddit
  (wallstreetbets, stocks, investing, options, …), X search (pay-per-use, capped), and posts by the
  traders in weights/x_accounts.yaml. Each post is labelled beat / miss / neutral / irrelevant —
  by Claude if `ANTHROPIC_API_KEY` is set, by keyword rules otherwise — into a crowd score −1…+1.

Scored as the `pre_earnings` pillar (weight 5, only for upcoming reporters; exempt from
min_coverage). Every snapshot is stored, and `python -m swingrank expect --grade` (also run nightly,
shown on the Research page) checks each signal against the actual surprise and the 2-day price
reaction. No free archive of old posts exists, so this scorecard is the only evidence — raise or
cut the weight once ~100+ reports are graded.
