// signals.mjs: Rick's own market signals, computed from Hyperliquid hourly candles and funding.
// Definitions match the Nov 2026 backtest (newflags.py):
//   funding z   = (7-day average hourly funding) vs its own last 60 days, in standard deviations
//   crowded     = |z| > 1.5.  z > 1.5: longs are crowded.  z < -1.5: shorts are crowded.
//   flush       = an hourly candle whose range is over 3x the median of the prior 168 and whose dollar volume is
//                 over 3x the average of the prior 168. Down-flush = it closed below its open.
// Used three ways by the bot:
//   flags(coin, side)  logged on every copy, and used for the "crowded side" skip
//   ideas()            Rick's own trade ideas: long after a down-flush, long when funding is very negative
//   tick(coins)        refreshes a few coins per loop so the bot never bursts the API
import fs from 'node:fs';
import path from 'node:path';

const H = 36e5, D = 864e5;
export const Z_CROWD = 1.5, FLUSH_X = 3, LOOK = 168, F7 = 168, F60 = 1440, F60_MIN = 336, F7_MIN = 72;

const mean = a => a.reduce((x, y) => x + y, 0) / a.length;
const median = a => { const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };

// funding: [[hourMs, rate], ...] ascending. Returns z at the latest hour, or null without enough history.
export function fundingZ(funding) {
  if (funding.length < F60_MIN + F7_MIN) return null;
  const r = funding.map(x => x[1]), f7 = [];
  let s = 0;
  for (let i = 0; i < r.length; i++) { s += r[i]; if (i >= F7) s -= r[i - F7]; f7.push(i + 1 >= F7_MIN ? s / Math.min(i + 1, F7) : null); }
  const w = f7.slice(-F60).filter(x => x != null);
  if (w.length < F60_MIN) return null;
  const m = mean(w), sd = Math.sqrt(w.reduce((a, x) => a + (x - m) ** 2, 0) / (w.length - 1));
  return sd > 0 ? (f7.at(-1) - m) / sd : null;
}

// candles: closed hourly candles ascending [{t,o,h,l,c,v}]. Returns flushes among the last `recent` candles.
export function flushes(c, recent = 12) {
  const out = [];
  for (let i = Math.max(LOOK, c.length - recent); i < c.length; i++) {
    const prior = c.slice(i - LOOK, i);
    const rng = x => (x.h - x.l) / x.c, vol = x => x.v * x.c;
    if (rng(c[i]) > FLUSH_X * median(prior.map(rng)) && vol(c[i]) > FLUSH_X * mean(prior.map(vol)))
      out.push({ t: c[i].t, dir: Math.sign(c[i].c - c[i].o), movePct: (c[i].c / c[i].o - 1) * 100 });
  }
  return out;
}

export function makeSignals({ hl, dir, log = () => {} }) {
  const FILE = path.join(dir, 'signals-cache.json');
  let S = {};   // coin -> { at, funding: [[t, r]], candles: [...], z, fl: [...] , err }
  try { S = JSON.parse(fs.readFileSync(FILE, 'utf8')); } catch { /* first run */ }
  let saved = 0;

  async function refresh(coin, now) {
    const s = S[coin] || (S[coin] = { funding: [] });
    let from = s.funding.length ? s.funding.at(-1)[0] + 1 : now - 70 * D;
    for (let page = 0; page < 5 && from < now - H; page++) {   // 500 hourly records per call
      const f = await hl({ type: 'fundingHistory', coin, startTime: from, endTime: now }) || [];
      for (const x of f) s.funding.push([Math.floor(x.time / H) * H, +x.fundingRate]);
      if (f.length < 500) break;
      from = f.at(-1).time + 1;
    }
    s.funding = s.funding.filter(x => x[0] >= now - 70 * D);
    const c = (await hl({ type: 'candleSnapshot', req: { coin, interval: '1h', startTime: now - 9 * D, endTime: now } }) || [])
      .map(x => ({ t: x.t, o: +x.o, h: +x.h, l: +x.l, c: +x.c, v: +x.v })).filter(x => x.t + H <= now);   // closed candles only
    s.z = fundingZ(s.funding);
    s.fl = c.length > LOOK ? flushes(c) : [];
    s.px = c.length ? c.at(-1).c : null; s.n = c.length; s.at = now; delete s.err;
  }

  // Refresh up to `max` coins that are stale (older than 30 min). Called once per bot loop.
  async function tick(coins, max = 3, now = Date.now()) {
    const stale = coins.filter(c => !S[c] || !S[c].at || now - S[c].at > 30 * 6e4).sort((a, b) => ((S[a] || {}).at || 0) - ((S[b] || {}).at || 0));
    for (const coin of stale.slice(0, max)) {
      try { await refresh(coin, now); }
      catch (e) { (S[coin] ||= { funding: [] }).err = String(e.message || e); S[coin].at = now - 20 * 6e4; if (e.rateLimited) throw e; }
    }
    if (stale.length && now - saved > 5 * 6e4) { saved = now; try { fs.writeFileSync(FILE + '.tmp', JSON.stringify(S)); fs.renameSync(FILE + '.tmp', FILE); } catch { /* cache only */ } }
    return { warm: coins.filter(c => S[c] && S[c].at && !S[c].err && now - S[c].at < 2 * H).length, total: coins.length };
  }

  const fresh = (coin, now) => { const s = S[coin]; return s && s.at && !s.err && now - s.at < 2 * H ? s : null; };

  // Flags for a trade on `coin` in direction `side` (+1 long, -1 short). null fields = no data yet.
  function flags(coin, side, now = Date.now()) {
    const s = fresh(coin, now);
    if (!s) return { fundZ: null, crowdSame: null, crowdOther: null, flushFor: null, flushChase: null };
    const z = s.z, fl = (s.fl || []).filter(f => f.t >= now - 13 * H);
    return { fundZ: z == null ? null : +z.toFixed(2),
             crowdSame: z == null ? null : side * z > Z_CROWD,     // this trade is on the crowded side
             crowdOther: z == null ? null : side * z < -Z_CROWD,
             flushFor: fl.some(f => f.dir === -side),              // a forced move against this side just happened
             flushChase: fl.some(f => f.dir === side) };
  }

  // Rick's own long ideas right now. A flush counts only within 2 hours of its candle closing.
  function ideas(coins, now = Date.now()) {
    const out = [];
    for (const coin of coins) {
      const s = fresh(coin, now); if (!s) continue;
      const f = (s.fl || []).filter(x => x.dir < 0 && now - (x.t + H) <= 2 * H).at(-1);
      if (f) out.push({ coin, kind: 'down-flush', detail: `hourly candle fell ${Math.abs(f.movePct).toFixed(1)}% on 3x+ volume`, z: s.z });
      else if (s.z != null && s.z < -Z_CROWD) out.push({ coin, kind: 'funding very negative', detail: `7-day funding is ${Math.abs(s.z).toFixed(1)} std devs below its 60-day norm (shorts crowded)`, z: s.z });
    }
    return out;
  }

  return { tick, flags, ideas, state: () => S };
}
