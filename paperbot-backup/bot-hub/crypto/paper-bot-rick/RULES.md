# Rick paper bot: pass/fail rules

Written 2026-11-14, before the results are in. The installer records this file's hash and date in
`rules.lock.json`, and the dashboard shows whether the file has changed since.

## Lane 1: Rick's own signals (long when funding is very negative, long after a down-flush)
- **Unit of evidence:** an episode. Signal trades opened within 6 hours of each other count as one episode.
- **Judged at:** 15 closed episodes.
- **Pass:** the average episode return beats the random twins over the same episodes by at least 1 percentage point, after costs.
- **Fail:** anything else at 15 episodes. The lane is switched off.
- **Early stop:** the lane switches itself off if its total P&L (closed plus open) reaches −5% of the starting account (−$500). The bot enforces this.

## Lane 2: copies (new positions only, 3-hour wait, no bets over 5% of the trader's account, no crowded side, 3-day exit)
- **Judged at:** 50 closed copies.
- **Pass:** over the same dates and after costs, Rick's copies beat both the perps copy bot and BTC buy-and-hold.
- **Fail:** anything else at 50 closed copies.

## Controls (logged only)
- BTC buy-and-hold since the bot started.
- A random twin for every signal trade: random other Coinbase coin, same dollars, same entry and exit times, 0.2% round-trip cost.
- Every copy skipped by the big-bet or crowded-side rule is followed for 72 hours, to see whether the skip helped.

## Changing the rules
- No rule or setting of a lane changes before its judgment point, except limits that only reduce risk.
- Any change is added to the log below with its date, and that lane's count restarts.
- Real money needs a pass here first, then a separate decision.

## Change log
- 2026-11-14: rules written.
- 2026-11-14: own-signal lane switched off. A redone backtest against random twins showed no edge (funding-negative -0.2%, down-flush -0.8% per episode vs a random coin).
