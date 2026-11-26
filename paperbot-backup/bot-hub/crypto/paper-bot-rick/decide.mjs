// decide.mjs: the Rick bot's own decision layer.
// Every copy the bot is about to make is scored 0–10 from lessons learned so far, then approved or rejected.
//   "decide": { "mode": "shadow" }   (default) score and log every decision, trade as before
//   "decide": { "mode": "enforce" }  skip rejected trades and size approved ones by score
//   "decide": { "mode": "off" }      do nothing
// Each decision is written to decisions.csv and stored on the position, so `node decide-report.mjs`
// can compare approved vs rejected copies once they close.
//
// Where each piece comes from:
//   SwingRank Crypto rank of the coin (side-adjusted)       ~/swingrank-crypto/out/rank.json
//   TrendRider bear gate: BTC daily < SMA200 and ADX > 18 -> no new longs (TrendRider's one part that worked)
//   Coin 1h trend: EMA50 vs EMA200 agrees with the side    (TrendRider regime)
//   Not chasing: 24h move in the trade's direction < 8%
//   Volume: last 24h vs prior 7 days                       (TrendRider volume confirmation)
//   Funding: the side isn't paying heavy funding           (crowding)
//   Consensus: another watched wallet holds the same side  (smart money)
//   Wallet streak: 4 losing copies in a row pauses that wallet (removing wallets mid-trade lost $501)
//   Concentration: <= 2 copies per contract, <= maxSidePct of equity on one side (HYPE/ZEC carried the bot)
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const DECIDE_DEFAULTS = {
  mode: 'shadow', minScore: 5, rankPath: '~/swingrank-crypto/out/rank.json', rankMaxAgeH: 6,
  newsPath: './news.json', newsMaxAgeH: 3,   // written by news.mjs; logged with each decision, not scored
  maxChase24hPct: 8, heavyFundingPerHour: 0.000025, lossStreak: 4, maxPerContract: 2, maxSidePct: 150,
  sizeHigh: 1.25, sizeHighAt: 8, sizeLow: 0.75, sizeLowBelow: 6,
  weights: { rank: 2.5, btc: 1.5, trend: 1.5, chase: 1, volume: 1, funding: 1, consensus: 1.5 },
};
const H = 36e5, D = 864e5;
const expand = p => p.startsWith('~') ? path.join(os.homedir(), p.slice(1)) : p;

// ---------- indicators ----------
export function ema(xs, n) { const k = 2 / (n + 1); let e = null; const out = [];
  for (const x of xs) { e = e == null ? x : x * k + e * (1 - k); out.push(e); } return out; }
export function sma(xs, n) { if (xs.length < n) return null; let s = 0; for (let i = xs.length - n; i < xs.length; i++) s += xs[i]; return s / n; }
export function adx(c, n = 14) { // Wilder's ADX on candles [{h,l,c}]
  if (c.length < 2 * n + 1) return null;
  let tr = 0, pdm = 0, ndm = 0; const dx = [];
  for (let i = 1; i < c.length; i++) {
    const up = c[i].h - c[i - 1].h, dn = c[i - 1].l - c[i].l;
    const t = Math.max(c[i].h - c[i].l, Math.abs(c[i].h - c[i - 1].c), Math.abs(c[i].l - c[i - 1].c));
    const p = up > dn && up > 0 ? up : 0, m = dn > up && dn > 0 ? dn : 0;
    if (i <= n) { tr += t; pdm += p; ndm += m; if (i < n) continue; }
    else { tr = tr - tr / n + t; pdm = pdm - pdm / n + p; ndm = ndm - ndm / n + m; }
    const pdi = 100 * pdm / tr, ndi = 100 * ndm / tr;
    dx.push(pdi + ndi ? 100 * Math.abs(pdi - ndi) / (pdi + ndi) : 0);
  }
  if (dx.length < n) return null;
  let a = dx.slice(0, n).reduce((x, y) => x + y, 0) / n;
  for (let i = n; i < dx.length; i++) a = (a * (n - 1) + dx[i]) / n;
  return a;
}

// ---------- the decider ----------
export function makeDecider({ hl, dir, log = () => {}, signals = null }) {
  const cache = new Map();        // key -> { at, v }
  const theirs = new Map();       // addr -> Map(coin -> side)
  const DEC_PATH = path.join(dir, 'decisions.csv');
  let rank = { at: 0, mtime: 0, data: null };

  async function cached(key, ttl, fn) {
    const c = cache.get(key);
    if (c && Date.now() - c.at < ttl) return c.v;
    try { const v = await fn(); cache.set(key, { at: Date.now(), v }); return v; }
    catch (e) { if (c) return c.v; throw e; }
  }
  const candles = (coin, iv, days) => cached(`c|${coin}|${iv}`, iv === '1d' ? 3 * H : 15 * 6e4, async () => {
    const now = Date.now();
    const r = await hl({ type: 'candleSnapshot', req: { coin, interval: iv, startTime: now - days * D, endTime: now } });
    return (r || []).map(x => ({ t: x.t, o: +x.o, h: +x.h, l: +x.l, c: +x.c, v: +x.v }));
  });
  const fundingNow = () => cached('funding', 5 * 6e4, async () => {
    const [meta, ctx] = await hl({ type: 'metaAndAssetCtxs' });
    const out = {}; meta.universe.forEach((u, i) => { out[u.name] = +(ctx[i] && ctx[i].funding) || 0; }); return out;
  });
  let news = { mtime: 0, data: null };
  function readNews(o) {   // outside data from news.mjs: Fear & Greed, headline tone and events per coin
    const p = o.newsPath.startsWith('.') ? path.join(dir, o.newsPath) : expand(o.newsPath);
    try {
      const m = fs.statSync(p).mtimeMs;
      if (m !== news.mtime) news = { mtime: m, data: JSON.parse(fs.readFileSync(p, 'utf8')) };
      return (Date.now() - Date.parse(news.data.generated)) / H <= o.newsMaxAgeH ? news.data : null;
    } catch { return null; }
  }
  function readRank(o) {
    const p = expand(o.rankPath);
    try {
      const m = fs.statSync(p).mtimeMs;
      if (m !== rank.mtime) rank = { mtime: m, data: JSON.parse(fs.readFileSync(p, 'utf8')) };
      const ageH = (Date.now() - Date.parse(rank.data.generated)) / H;
      return ageH <= o.rankMaxAgeH ? rank.data : null;
    } catch { return null; }
  }

  async function btcRegime() {
    const d = await candles('BTC', '1d', 260), done = d.slice(0, -1);   // last daily candle is still forming
    const closes = done.map(x => x.c), s200 = sma(closes, 200), a = adx(done.slice(-60));
    const last = closes.at(-1);
    return { btc: last, sma200: s200, adx: a, above: s200 != null ? last > s200 : null,
             bearGate: s200 != null && a != null && last < s200 && a > 18 };
  }

  async function coinContext(coin) {
    const c = (await candles(coin, '1h', 12)).slice(0, -1);
    if (c.length < 210) return { ok: false };
    const cl = c.map(x => x.c), e50 = ema(cl, 50).at(-1), e200 = ema(cl, 200).at(-1);
    const last = cl.at(-1), ret24 = last / cl.at(-25) - 1;
    const v24 = c.slice(-24).reduce((a, x) => a + x.v * x.c, 0);
    const v7 = c.slice(-24 * 8, -24).reduce((a, x) => a + x.v * x.c, 0) / 7;
    return { ok: true, trendUp: e50 > e200, ret24, volRatio: v7 > 0 ? v24 / v7 : null };
  }

  // Called from syncWallet with each wallet's current positions, for the consensus check.
  function observe(addr, positions) {
    const m = new Map(); for (const [coin, t] of positions) m.set(coin, Math.sign(t.szi)); theirs.set(addr, m);
  }

  // ctx: { cfg, w, coin, side (+1/-1), name, st, equity, notional(p) }
  async function decide(ctx) {
    const o = { ...DECIDE_DEFAULTS, ...(ctx.cfg.decide || {}), weights: { ...DECIDE_DEFAULTS.weights, ...((ctx.cfg.decide || {}).weights || {}) } };
    if (o.mode === 'off') return null;
    const { coin, side, w, st } = ctx, W = o.weights, f = {}, why = [], veto = [];
    let pts = 0, max = 0;
    const add = (key, ok, label, detail) => { max += W[key]; if (ok == null) { f[key] = null; max -= W[key]; return; }
      const v = typeof ok === 'number' ? ok : ok ? 1 : 0; f[key] = +v.toFixed(2); pts += W[key] * v;
      why.push(`${label} ${v >= 0.5 ? '+' : '-'}${detail ? ' (' + detail + ')' : ''}`); };

    // 1) SwingRank Crypto
    const r = readRank(o), rc = r && r.coins && r.coins[coin];
    if (rc && rc.score != null) { const s = side > 0 ? rc.score : 100 - rc.score; add('rank', Math.min(1, Math.max(0, s / 80)), 'SwingRank', `#${rc.rank} score ${Math.round(rc.score)}`); f.rankScore = rc.score; }
    else add('rank', null);
    // 2) BTC regime + TrendRider bear gate
    try {
      const b = await btcRegime(); f.btcAboveSma200 = b.above; f.btcAdx = b.adx && +b.adx.toFixed(1);
      add('btc', b.above == null ? null : side > 0 ? b.above : !b.above, 'BTC regime', b.above ? 'above 200d' : 'below 200d');
      if (side > 0 && b.bearGate) veto.push('TrendRider bear gate: BTC below 200d SMA with ADX > 18');
    } catch (e) { add('btc', null); }
    // 3–5) coin trend, chase, volume
    try {
      const c = await coinContext(coin);
      if (c.ok) {
        f.trendUp = c.trendUp; f.ret24 = +c.ret24.toFixed(4); f.volRatio = c.volRatio && +c.volRatio.toFixed(2);
        add('trend', side > 0 ? c.trendUp : !c.trendUp, '1h trend', c.trendUp ? 'EMA50 > EMA200' : 'EMA50 < EMA200');
        add('chase', c.ret24 * side * 100 < o.maxChase24hPct, 'not chasing', `${(c.ret24 * 100).toFixed(1)}% in 24h`);
        add('volume', c.volRatio == null ? null : c.volRatio >= 1, 'volume', c.volRatio ? `${c.volRatio.toFixed(2)}x` : '');
      } else { add('trend', null); add('chase', null); add('volume', null); }
    } catch (e) { add('trend', null); add('chase', null); add('volume', null); }
    // 6) funding paid by this side (hourly rate)
    try { const fr = (await fundingNow())[coin]; f.fundingRate = fr;
      add('funding', fr == null ? null : fr * side < o.heavyFundingPerHour, 'funding', fr != null ? `${(fr * 100).toFixed(4)}%/h` : '');
    } catch (e) { add('funding', null); }
    // 7) consensus among watched wallets
    let same = 0; for (const [a, m] of theirs) if (a !== w.addr && m.get(coin) === side) same++;
    f.sameSide = same; add('consensus', same >= 1, 'other wallets same side', String(same));
    // vetoes: wallet streak, concentration
    const mine = st.closed.filter(p => p.addr === w.addr).slice(-o.lossStreak);
    if (mine.length === o.lossStreak && mine.every(p => p.pnl <= 0)) veto.push(`wallet paused: last ${o.lossStreak} copies lost`);
    const onContract = st.open.filter(p => p.name === ctx.name && p.contracts > 0).length;
    if (onContract >= o.maxPerContract) veto.push(`${onContract} copies already on ${ctx.name}`);
    const sideUsd = st.open.filter(p => p.side === side && p.contracts > 0).reduce((a, p) => a + ctx.notional(p), 0);
    // news context: recorded only. It never changes the score, the approval or the size.
    // Rick's market signals (signals.mjs): recorded here; the bot applies the crowded-side skip itself
    const sg = signals ? signals.flags(coin, side) : {}, b01 = v => v == null ? null : v ? 1 : 0;
    f.fundZ = sg.fundZ ?? null; f.crowdSame = b01(sg.crowdSame); f.crowdOther = b01(sg.crowdOther);
    f.flushFor = b01(sg.flushFor); f.flushChase = b01(sg.flushChase);
    const nw = readNews(o), nc = nw && nw.coins && nw.coins[coin];
    f.fng = nw && nw.fng ? nw.fng.value : null;
    f.newsN24 = nc ? nc.n24 : null; f.newsNet24 = nc ? nc.net24 : null; f.newsNet72 = nc ? nc.net72 : null;
    f.newsWith = nc && nc.net24 ? Math.sign(nc.net24 * side) : nc ? 0 : null;      // +1 headlines agree with the trade, -1 against
    f.newsEvents = nc ? nc.events24.join(' ') : null;
    f.macro24 = nw && nw.market ? nw.market.macro24 : null; f.mktNet24 = nw && nw.market ? nw.market.net24 : null;
    f.sidePct = Math.round(sideUsd / ctx.equity * 100);
    if (f.sidePct > o.maxSidePct) veto.push(`${f.sidePct}% of equity already ${side > 0 ? 'long' : 'short'}`);

    const score = max > 0 ? +(pts / max * 10).toFixed(1) : null;
    const approve = !veto.length && score != null && score >= o.minScore;
    const mult = !approve ? 0 : score >= o.sizeHighAt ? o.sizeHigh : score < o.sizeLowBelow ? o.sizeLow : 1;
    const dec = { at: Date.now(), mode: o.mode, score, approve, mult, veto, why, f, coverage: +(max / Object.values(W).reduce((a, b) => a + b, 0)).toFixed(2) };
    writeCsv(ctx, dec);
    log(`decision ${o.mode}: ${w.label || w.addr.slice(0, 6)} ${side > 0 ? 'long' : 'short'} ${coin} score ${score} -> ${approve ? 'APPROVE' : 'REJECT'}${veto.length ? ' [' + veto.join('; ') + ']' : ''}` +
      (f.fng != null || f.newsN24 != null ? ` | news: F&G ${f.fng ?? '?'}, ${coin} ${f.newsN24 ?? '?'} headlines 24h net ${f.newsNet24 ?? '?'}${f.newsEvents ? ', events ' + f.newsEvents : ''}` : ' | news: none'));
    return dec;
  }

  function writeCsv(ctx, d) {
    const HEAD = 'time,mode,wallet,label,coin,side,score,approve,mult,coverage,veto,rank,btc,trend,chase,volume,funding,consensus,fng,news_n24,news_net24,news_net72,news_with,news_events,macro24,market_net24,fund_z,crowd_same,crowd_other,flush_for,flush_chase,why';
    if (fs.existsSync(DEC_PATH) && fs.readFileSync(DEC_PATH, 'utf8').split('\n')[0] !== HEAD)   // older column layout: keep it under another name
      fs.renameSync(DEC_PATH, DEC_PATH.replace(/\.csv$/, `-old-${new Date().toISOString().slice(0, 16).replace(/[:T]/g, '')}.csv`));
    if (!fs.existsSync(DEC_PATH)) fs.writeFileSync(DEC_PATH, HEAD + '\n');
    const q = v => { v = String(v ?? ''); return /[,"\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
    fs.appendFileSync(DEC_PATH, [new Date(d.at).toISOString(), d.mode, ctx.w.addr, ctx.w.label || '', ctx.coin, ctx.side > 0 ? 'long' : 'short',
      d.score, d.approve ? 1 : 0, d.mult, d.coverage, d.veto.join('; '), d.f.rank, d.f.btc, d.f.trend, d.f.chase, d.f.volume, d.f.funding, d.f.consensus, d.f.fng, d.f.newsN24, d.f.newsNet24, d.f.newsNet72, d.f.newsWith, d.f.newsEvents, d.f.macro24, d.f.mktNet24, d.f.fundZ, d.f.crowdSame, d.f.crowdOther, d.f.flushFor, d.f.flushChase, d.why.join('; ')].map(q).join(',') + '\n');
  }

  return { decide, observe };
}
