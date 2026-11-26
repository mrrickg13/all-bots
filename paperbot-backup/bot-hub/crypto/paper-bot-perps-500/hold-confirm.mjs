// hold-confirm.mjs: "copy only after the trader has held N hours" for both paper bots.
// Backtest (Sep–Oct 2026): spot longs copied 3h late made more than copying at entry (quick losers drop out);
// for 3-perps the same held on perps. Set confirmHours globally or per wallet in config.json.
// When a position is first seen, its real open time comes from the trader's recent fills, so a restart doesn't reset the clock.
export const confirmHoursOf = (cfg, w) => +(w.confirmHours ?? cfg.confirmHours ?? 0) || 0;

export function makeHoldClock(hl, st, log = () => {}) {
  st.heldSince ||= {};
  const cache = {};
  async function recentFills(addr) {
    const c = cache[addr]; if (c && Date.now() - c.at < 60e3) return c.fl;
    const out = [], seen = new Set(); let from = Date.now() - 3 * 864e5;
    for (let page = 0; page < 4; page++) { // oldest first, 2,000 per page
      const got = await hl({ type: 'userFillsByTime', user: addr, startTime: from, aggregateByTime: true }) || [];
      let n = 0; for (const f of got) { const id = f.tid + '|' + f.time; if (!seen.has(id)) { seen.add(id); out.push(f); n++; } }
      if (got.length < 2000 || !n) break; from = Math.max(...got.map(f => f.time));
    }
    cache[addr] = { at: Date.now(), fl: out }; return out;
  }
  async function openedAt(addr, coin, side) { // last fill that took them from flat or the other side into this side
    let t = null;
    try { for (const f of (await recentFills(addr)).filter(f => f.coin === coin).sort((a, b) => a.time - b.time)) {
      const sp = +f.startPosition, end = sp + (f.side === 'B' ? 1 : -1) * +f.sz;
      if (Math.sign(end) === side && Math.sign(sp) !== side) t = f.time; } }
    catch (e) { log('hold clock: fills lookup failed, timing from now: ' + e.message); return Date.now(); }
    return t ?? Date.now() - 3 * 864e5; // no opening fill in 3 days: held longer than that
  }
  // returns hours held so far (and remembers it); null if confirmHours is off
  async function held(addr, coin, side) {
    const k = addr + '|' + coin, h = st.heldSince[k];
    if (!h || h.side !== side) st.heldSince[k] = { side, t: await openedAt(addr, coin, side) };
    return (Date.now() - st.heldSince[k].t) / 36e5;
  }
  function forget(addr, live) { for (const k of Object.keys(st.heldSince)) { const [a, c] = k.split('|'); if (a === addr && !live.has(c)) delete st.heldSince[k]; } }
  return { held, forget };
}
