// exchange.mjs: where the copy bot "trades". Shared by paper-bot.mjs and scout.mjs.
// config.json: "exchange": "coinbase" (default) or "robinhood".
// Robinhood: optional robinhood-key.json {"apiKey":"rh-api-...","privateKeyBase64":"..."} (chmod 600) gives real
// quotes (spread included) and the exact API-tradable list. Without it: published coin list + Hyperliquid price ± spread.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

// Robinhood US crypto list (support pages and listings, 2026). Used when no API key is set up.
export const RH_FALLBACK = ['AAVE','ADA','AERO','ALGO','APE','ARB','ASTER','ATOM','AVAX','AVNT','AXS','BAT','BCH','BERA','BILL','BIO','BNB','BONK',
  'BTC','CASHCAT','CC','COMP','CRV','DOGE','DOT','EIGEN','ENA','ETC','ETH','FET','FLOKI','FLR','GRT','HBAR','HYPE','IMX','INJ','JTO','JUP','LDO',
  'LINK','LIT','LTC','MANA','MEGA','MEW','MNT','MOODENG','MORPHO','NEAR','ONDO','OP','ORCA','PAXG','PENGU','PEPE','PNUT','POL','POPCAT','PYTH',
  'QNT','RAY','RENDER','SEI','SHIB','SOL','SUI','SYRUP','TRUMP','UNI','W','WIF','WLD','WLFI','XCN','XLM','XPL','XRP','ZEC','ZORA','ZRX'];

export const exSym = hl => (/^k[A-Z0-9]/.test(hl) ? hl.slice(1) : hl).toUpperCase(); // kPEPE -> PEPE

export async function makeExchange(cfg, dir, log = () => {}) {
  const key = String(cfg.exchange || 'coinbase').toLowerCase();
  return key === 'robinhood' ? robinhood(cfg, dir, log) : coinbase(cfg);
}

function coinbase(cfg) {
  const CB = 'https://api.exchange.coinbase.com', H = { headers: { 'User-Agent': 'paper-bot/2.1', 'Accept': 'application/json' } };
  const get = async p => { const r = await fetch(CB + p, H); if (!r.ok) throw new Error('Coinbase HTTP ' + r.status); return r.json(); };
  return {
    key: 'coinbase', name: 'Coinbase', feePct: cfg.feePct ?? 0.6, scoutFeePct: cfg.feePct ?? 0.6, live: true,
    costNote: `${cfg.feePct ?? 0.6}% fee per side at real Coinbase bid/ask`,
    async listing() {
      const j = await get('/products');
      return [...new Set(j.filter(p => p.quote_currency === 'USD' && p.status === 'online' && !p.trading_disabled).map(p => String(p.base_currency).toUpperCase()))].sort();
    },
    async quote(hlCoin) {
      const j = await get(`/products/${exSym(hlCoin)}-USD/ticker`);
      const t = { bid: +j.bid, ask: +j.ask };
      if (!(t.bid > 0 && t.ask > 0)) throw new Error('no Coinbase quote for ' + exSym(hlCoin));
      return t;
    }
  };
}

function robinhood(cfg, dir, log) {
  const spread = cfg.rhSpreadPct ?? 0.95;
  let cred = null;
  try {
    const f = path.join(dir, 'robinhood-key.json');
    if (fs.existsSync(f)) {
      const c = JSON.parse(fs.readFileSync(f, 'utf8'));
      let seed = Buffer.from(c.privateKeyBase64, 'base64');
      if (seed.length === 64) seed = seed.subarray(0, 32);
      if (seed.length !== 32) throw new Error('privateKeyBase64 must decode to 32 bytes');
      const pk = crypto.createPrivateKey({ key: Buffer.concat([Buffer.from('302e020100300506032b657004220420', 'hex'), seed]), format: 'der', type: 'pkcs8' });
      cred = { apiKey: c.apiKey, pk };
    }
  } catch (e) { log('Robinhood key file unusable, using published list + estimated spread: ' + e.message); }
  const BASE = 'https://trading.robinhood.com';
  async function rh(pathQ) {
    const ts = Math.floor(Date.now() / 1000).toString();
    const sig = crypto.sign(null, Buffer.from(cred.apiKey + ts + pathQ + 'GET'), cred.pk).toString('base64');
    const r = await fetch(BASE + pathQ, { headers: { 'x-api-key': cred.apiKey, 'x-signature': sig, 'x-timestamp': ts } });
    if (!r.ok) throw new Error('Robinhood HTTP ' + r.status + ' ' + pathQ);
    return r.json();
  }
  let apiOk = !!cred, warned = false;
  const fallbackQuote = (hlCoin, mids) => {
    const m = +(mids || {})[hlCoin];
    if (!(m > 0)) throw new Error('no price for ' + hlCoin);
    return { bid: m, ask: m, fee: spread };
  };
  return {
    key: 'robinhood', name: 'Robinhood', scoutFeePct: spread,
    get live() { return apiOk; },
    get feePct() { return apiOk ? 0 : spread; },
    get costNote() { return apiOk ? 'real Robinhood quotes (spread included)' : `Hyperliquid price with an estimated ${spread}% Robinhood spread per side`; },
    async listing() {
      if (apiOk) {
        try {
          const out = []; let p = '/api/v1/crypto/trading/trading_pairs/';
          for (let i = 0; i < 20 && p; i++) {
            const j = await rh(p);
            for (const x of j.results || []) if (/-USD$/.test(x.symbol) && (x.status ? x.status === 'tradable' : true) && x.is_api_tradable !== false) out.push(x.symbol.replace(/-USD$/, ''));
            p = j.next ? (u => u.pathname + u.search)(new URL(j.next)) : null;
          }
          if (out.length) return [...new Set(out)].sort();
          throw new Error('empty trading pair list');
        } catch (e) { apiOk = false; log('Robinhood API failed, falling back to published list + estimated spread: ' + e.message); }
      }
      return RH_FALLBACK;
    },
    async quote(hlCoin, mids) {
      if (apiOk) {
        try {
          const j = await rh(`/api/v1/crypto/marketdata/best_bid_ask/?symbol=${exSym(hlCoin)}-USD`);
          const r = (j.results || [])[0];
          const t = { bid: +r.bid_inclusive_of_sell_spread, ask: +r.ask_inclusive_of_buy_spread };
          if (t.bid > 0 && t.ask > 0) return t;
          throw new Error('bad quote');
        } catch (e) { if (!warned) { log('Robinhood quote failed, using estimate: ' + e.message); warned = true; } }
      }
      return fallbackQuote(hlCoin, mids);
    }
  };
}
