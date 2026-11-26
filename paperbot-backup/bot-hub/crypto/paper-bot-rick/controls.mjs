// controls.mjs: the yardsticks Rick's results are judged against. Nothing here places or changes a trade.
//   1. BTC buy-and-hold since the bot started.
//   2. Random twin: for every "Rick signal" trade, a random long on a different Coinbase coin,
//      same dollars, same entry and exit times. If the twins do as well, the signal adds nothing.
//   3. Skipped trades: every copy Rick deliberately skipped (big bet, crowded side) is followed for the
//      same holding period, to see whether the skip saved money or cost it.
// Prices come from Hyperliquid hourly candles (the close of the candle containing the moment).
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

const H = 36e5, COST = 0.002;                 // 0.2% round trip charged to twins and skipped trades
const TRACKED_SKIPS = ['Big bet by trader', 'Crowded side'];
const keyOf = p => `${p.addr}|${p.coin}|${p.openTime}`;

export function makeControls({ hl, dir, log = () => {} }) {
  async function pxAt(coin, t) {
    const c = await hl({ type: 'candleSnapshot', req: { coin, interval: '1h', startTime: t - 3 * H, endTime: t + H } }) || [];
    if (!c.length) return null;
    const hit = c.find(x => x.t <= t && t < x.t + H) || c.filter(x => x.t <= t).at(-1) || c[0];
    return +hit.c;
  }

  // One small step per loop (at most `budget` API calls), so it never slows the bot.
  async function tick(st, { coins, now = Date.now(), holdHours = 72, budget = 2 }) {
    const C = st.ctl ||= { twins: {}, shadows: [] };
    let calls = 0; const spend = () => ++calls <= budget;
    if (C.btc0 == null && spend()) { const p = await pxAt('BTC', st.startedAt); if (p) C.btc0 = p; }
    // random twins for signal trades (open or closed, including ones opened before this was installed)
    const sig = [...st.open, ...st.closed].filter(p => p.signal);
    for (const p of sig) {
      const k = keyOf(p); let t = C.twins[k];
      if (!t) {
        if (!spend()) break;
        const pool = coins.filter(c => c !== p.coin); if (!pool.length) break;
        const coin = pool[Math.floor(Math.random() * pool.length)];
        const px = await pxAt(coin, p.openTime); if (!px) continue;
        t = C.twins[k] = { coin, for: p.coin, kind: p.signal, usd: p.invested, t0: p.openTime, px0: px };
      }
      if (t.ret == null && p.closeTime) {
        if (!spend()) break;
        const px = await pxAt(t.coin, p.closeTime); if (!px) continue;
        t.t1 = p.closeTime; t.px1 = px; t.ret = px / t.px0 - 1 - COST; t.pnl = t.usd * t.ret;
        t.parentRet = p.ret ?? (p.invested ? p.pnl / p.invested : null); t.parentPnl = p.pnl;
      }
    }
    // skipped trades: resolve once the holding period has passed
    for (const s of C.shadows) {
      if (s.ret != null || s.dead) continue;
      if (s.px0 == null) { if (!spend()) break; s.px0 = await pxAt(s.coin, s.t0); if (!s.px0) { s.dead = true; continue; } }
      if (now >= s.t0 + holdHours * H) { if (!spend()) break; const px = await pxAt(s.coin, s.t0 + holdHours * H); if (px) { s.px1 = px; s.ret = s.side * (px / s.px0 - 1) - COST; } }
    }
    if (C.shadows.length > 600) C.shadows.splice(0, C.shadows.length - 600);
  }

  // Called by the bot when it skips a copy for one of Rick's own rules.
  function shadowSkip(st, { label, coin, side, why, now = Date.now() }) {
    if (!TRACKED_SKIPS.includes(why)) return;
    const C = st.ctl ||= { twins: {}, shadows: [] };
    if (C.shadows.some(s => s.label === label && s.coin === coin && s.side === side && s.why === why && now - s.t0 < 72 * H)) return;
    C.shadows.push({ label, coin, side, why, t0: now });
  }

  // Signal trades opened within 6 hours of each other are one bet on the market, so they count as one episode.
  function episodes(st) {
    const sig = [...st.closed, ...st.open].filter(p => p.signal).sort((a, b) => a.openTime - b.openTime), out = [];
    for (const p of sig) { const e = out.at(-1); if (e && p.openTime - e.t1 < 6 * H) { e.ps.push(p); e.t1 = p.openTime; } else out.push({ t0: p.openTime, t1: p.openTime, ps: [p] }); }
    return out;
  }

  function summary(st, { btcNow, equityNow, bankroll, posPnl }) {
    const C = st.ctl || { twins: {}, shadows: [] };
    const sigClosed = st.closed.filter(p => p.signal), sigOpen = st.open.filter(p => p.signal);
    const lanePnl = sigClosed.reduce((a, p) => a + p.pnl, 0) + sigOpen.reduce((a, p) => a + posPnl(p), 0);
    const done = Object.values(C.twins).filter(t => t.ret != null && t.parentRet != null);
    const avg = xs => xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
    const eps = episodes(st), epsDone = eps.filter(e => e.ps.every(p => p.closeTime));
    const epRet = e => avg(e.ps.map(p => p.ret ?? p.pnl / p.invested));
    const epTwin = e => avg(e.ps.map(p => (C.twins[keyOf(p)] || {}).ret).filter(x => x != null));
    const shadows = {};
    for (const why of TRACKED_SKIPS) { const r = C.shadows.filter(s => s.why === why && s.ret != null).map(s => s.ret);
      shadows[why] = { n: r.length, pending: C.shadows.filter(s => s.why === why && s.ret == null && !s.dead).length, avg: avg(r), win: r.length ? r.filter(x => x > 0).length / r.length : null }; }
    return { btcRet: C.btc0 && btcNow ? btcNow / C.btc0 - 1 : null, rickRet: equityNow / bankroll - 1, since: st.startedAt,
             lanePnl, signals: { n: done.length, avg: avg(done.map(t => t.parentRet)), pnl: done.reduce((a, t) => a + (t.parentPnl || 0), 0) },
             twins: { n: done.length, avg: avg(done.map(t => t.ret)), pnl: done.reduce((a, t) => a + t.pnl, 0) },
             episodes: { total: eps.length, done: epsDone.length, avg: avg(epsDone.map(epRet)), twinAvg: avg(epsDone.map(epTwin).filter(x => x != null)) },
             copiesClosed: st.closed.filter(p => !p.signal).length, shadows, killed: st.sigKilled || null };
  }

  function rulesLock() {   // written by the installer: hash and date of RULES.md
    try { const l = JSON.parse(fs.readFileSync(path.join(dir, 'rules.lock.json'), 'utf8'));
      const now = crypto.createHash('sha256').update(fs.readFileSync(path.join(dir, 'RULES.md'))).digest('hex');
      return { ...l, intact: now === l.sha256 }; } catch { return null; }
  }

  function html(s) {
    const pc = (x, d = 1) => x == null ? '–' : (x >= 0 ? '+' : '') + (x * 100).toFixed(d) + '%';
    const cl = x => x == null ? '' : x >= 0 ? 'pos' : 'neg', $ = x => (x < 0 ? '-' : '+') + '$' + Math.abs(x).toFixed(0);
    const lock = rulesLock();
    const rows = Object.entries(s.shadows).map(([why, v]) => `<tr><td>Skipped: ${why.toLowerCase()}</td><td class="r">${v.n}${v.pending ? ` <span class="m">(+${v.pending} pending)</span>` : ''}</td><td class="r ${cl(v.avg)}">${pc(v.avg, 2)}</td><td class="r">${v.win == null ? '–' : Math.round(v.win * 100) + '%'}</td><td class="m">${v.avg == null ? '' : v.avg < 0 ? 'the skip saved money' : 'the skip cost money'}</td></tr>`).join('');
    return `<h2>Controls <span class="m" style="font-size:14px;font-weight:400">(what Rick has to beat; none of this trades)</span></h2>
<div class="sc"><table><tr><th>Yardstick</th><th class="r">Count</th><th class="r">Avg return</th><th class="r">Winners / total</th><th>Reading</th></tr>
<tr><td>Rick, whole account since ${new Date(s.since).toISOString().slice(0, 10)}</td><td class="r">–</td><td class="r ${cl(s.rickRet)}">${pc(s.rickRet, 2)}</td><td class="r">–</td><td class="m">vs BTC buy-and-hold <b class="${cl(s.btcRet)}">${pc(s.btcRet, 2)}</b></td></tr>
<tr><td>Rick signals (closed)</td><td class="r">${s.signals.n}</td><td class="r ${cl(s.signals.avg)}">${pc(s.signals.avg, 2)}</td><td class="r ${cl(s.signals.pnl)}">${s.signals.n ? $(s.signals.pnl) : '–'}</td><td class="m">lane P&amp;L incl. open: <b class="${cl(s.lanePnl)}">${$(s.lanePnl)}</b></td></tr>
<tr><td>Random twins of those trades</td><td class="r">${s.twins.n}</td><td class="r ${cl(s.twins.avg)}">${pc(s.twins.avg, 2)}</td><td class="r ${cl(s.twins.pnl)}">${s.twins.n ? $(s.twins.pnl) : '–'}</td><td class="m">${s.twins.n ? (s.signals.avg > s.twins.avg ? 'signals ahead of random' : 'signals no better than random') : 'filled in when signal trades close'}</td></tr>
<tr><td>Signal episodes (clusters count once)</td><td class="r">${s.episodes.done} of 15</td><td class="r ${cl(s.episodes.avg)}">${pc(s.episodes.avg, 2)}</td><td class="r">–</td><td class="m">twins over the same episodes: ${pc(s.episodes.twinAvg, 2)}</td></tr>
${rows}</table></div>
<p class="m">${s.killed ? `<b class="neg">Rick's own signals are OFF</b>: the lane hit its written loss limit on ${new Date(s.killed.at).toISOString().slice(0, 10)} (${$(s.killed.pnl)}). ` : ''}Copies closed: ${s.copiesClosed} of 50 needed to judge. ${lock ? `Rules locked ${String(lock.lockedAt).slice(0, 10)} (RULES.md, hash ${lock.sha256.slice(0, 10)}${lock.intact ? '' : ' — <b class="neg">file changed since it was locked</b>'}).` : 'No RULES.md lock found.'}</p>`;
  }

  return { tick, shadowSkip, summary, html, episodes };
}
