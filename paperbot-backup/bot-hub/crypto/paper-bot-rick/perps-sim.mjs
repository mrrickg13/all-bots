// perps-sim.mjs: JavaScript port of perps_sim.py, the paper engine for Coinbase US perpetual-style
// futures (-CDE). Same rules: whole contracts, intraday vs overnight margin (long/short rates from
// Coinbase), cross margin, liquidation when equity < required margin, hourly funding settled twice a
// day, per-contract fees and slippage. perps_sim.py stays the reference; test-sim.mjs checks this file
// reproduces test_sim.py to the cent.
// Additions over the Python: reduce() for partial closes, overnight-requirement helpers, save/load.

export const PRODUCTS_URL = 'https://api.coinbase.com/api/v3/brokerage/market/products?product_type=FUTURE&limit=1000';

// --- settings to verify against Coinbase's current Help Center (same defaults as perps_sim.py) ---
export const S = {
  intradayStart: 8 * 60,       // minutes after midnight ET; outside the window the overnight margin applies
  intradayEnd: 16 * 60,
  feePerContract: 0.20,        // USD per contract per side
  slippageBps: 5,              // market-order slippage, basis points
  fundingSettleHours: [0, 12], // UTC hours when accrued funding hits the balance
};
export function configure(c = {}) {
  const hm = v => { const [h, m] = String(v).split(':').map(Number); return h * 60 + (m || 0); };
  if (c.intradayStart != null) S.intradayStart = hm(c.intradayStart);
  if (c.intradayEnd != null) S.intradayEnd = hm(c.intradayEnd);
  if (c.feePerContract != null) S.feePerContract = +c.feePerContract;
  if (c.slippageBps != null) S.slippageBps = +c.slippageBps;
  if (Array.isArray(c.fundingSettleHoursUtc)) S.fundingSettleHours = c.fundingSettleHoursUtc.map(Number);
}

// Live contract sizes, margin rates, funding and index prices for every PERP. No auth needed.
// Returns { specs: {name: spec}, prices: {name: index price}, ids: {name: product_id} }.
export function parseProducts(data) {
  const specs = {}, prices = {}, ids = {};
  for (const p of (data && data.products) || []) {
    // Coinbase renamed "BTC PERP" to "BTC Perp" on 2026-11-09. Match any case and keep the upper-case names
    // the bots already use in state.json, so open positions and history still line up.
    const raw = (p.future_product_details && p.future_product_details.contract_display_name) || p.display_name || '';
    if (!/\bperp\b/i.test(raw)) continue;
    const name = raw.trim().replace(/\s+/g, ' ').toUpperCase();
    const d = p.future_product_details || {}, im = d.intraday_margin_rate || {}, om = d.overnight_margin_rate || {};
    const perp = d.perpetual_details || {};
    const spec = {
      contract_size: +(d.contract_size || 0),
      intraday_long: +im.long_margin_rate, intraday_short: +im.short_margin_rate,
      overnight_long: +om.long_margin_rate, overnight_short: +om.short_margin_rate,
      // US contracts publish funding at the top level of future_product_details; perpetual_details is empty
      funding_rate: +(d.funding_rate || perp.funding_rate || 0),
    };
    if (!(spec.contract_size > 0) || ![spec.intraday_long, spec.intraday_short, spec.overnight_long, spec.overnight_short].every(x => x > 0)) continue;
    specs[name] = spec; ids[name] = p.product_id;
    const px = +(d.index_price || p.index_price || p.mid_market_price || p.price || 0); // index price is the mark
    if (px > 0) prices[name] = px;
  }
  return { specs, prices, ids };
}
export async function fetchProducts(url = PRODUCTS_URL) {
  const r = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!r.ok) throw new Error('Coinbase products HTTP ' + r.status);
  return parseProducts(await r.json());
}

const ETF = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', weekday: 'short', hour: 'numeric', minute: 'numeric', hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit' });
export function etParts(t) {
  const p = Object.fromEntries(ETF.formatToParts(new Date(t)).map(x => [x.type, x.value]));
  return { weekday: p.weekday, min: +p.hour * 60 + +p.minute, day: `${p.year}-${p.month}-${p.day}` };
}
export function isIntraday(t) {
  const { weekday, min } = etParts(t);
  return weekday !== 'Sat' && weekday !== 'Sun' && S.intradayStart <= min && min < S.intradayEnd;
}

const r2 = x => +x.toFixed(2); // rounds like Python round(x, 2)
const HOUR = 36e5;

export class PerpAccount {
  constructor(futuresBalance, specs, saved = null) {
    this.balance = futuresBalance;
    this.specs = specs;
    this.positions = {};        // name -> { side, contracts, entry, opened }
    this.marks = {};            // name -> last price
    this.accrued = 0;           // funding owed (+) or due (-), not yet settled
    this.lastFundingHour = null;
    this.log = [];
    if (saved) Object.assign(this, { balance: saved.balance, positions: saved.positions || {}, marks: saved.marks || {},
                                     accrued: saved.accrued || 0, lastFundingHour: saved.lastFundingHour ?? null, log: saved.log || [] });
  }
  toJSON() { return { balance: this.balance, positions: this.positions, marks: this.marks, accrued: this.accrued,
                      lastFundingHour: this.lastFundingHour, log: this.log.slice(-500) }; }

  // ------------------------------------------------------------ valuation
  dir(side) { return side === 'long' ? 1 : -1; }
  notional(name, price) { const pos = this.positions[name], s = this.specs[name];
    return pos.contracts * s.contract_size * (price || this.marks[name] || pos.entry); }
  unrealized(name) { const pos = this.positions[name], s = this.specs[name], px = this.marks[name] ?? pos.entry;
    return this.dir(pos.side) * pos.contracts * s.contract_size * (px - pos.entry); }
  equity() { return this.balance - this.accrued + Object.keys(this.positions).reduce((a, n) => a + this.unrealized(n), 0); }
  rate(name, side, overnight) { const s = this.specs[name];
    return overnight ? (side === 'long' ? s.overnight_long : s.overnight_short) : (side === 'long' ? s.intraday_long : s.intraday_short); }
  // margin needed for the open positions; `overnight` forces the overnight rates regardless of the clock
  requiredMargin(now, overnight = !isIntraday(now)) {
    let req = 0;
    for (const [n, pos] of Object.entries(this.positions)) req += this.notional(n) * this.rate(n, pos.side, overnight);
    return req;
  }
  buyingPower(now) { return this.equity() - this.requiredMargin(now); }

  // ------------------------------------------------------------ trading
  fill(price, buying) { const slip = price * S.slippageBps / 10000; return buying ? price + slip : price - slip; }

  open(name, side, contracts, price, now) {
    if (contracts < 1 || !Number.isInteger(contracts)) throw new Error('whole contracts only');
    const s = this.specs[name], fill = this.fill(price, side === 'long');
    const need = contracts * s.contract_size * fill * this.rate(name, side, !isIntraday(now));
    const fee = contracts * S.feePerContract;
    if (need + fee > this.buyingPower(now)) { this.log.push([now, 'REJECTED', name, side, contracts, r2(need)]); return false; }
    const pos = this.positions[name];
    if (pos) {
      if (pos.side !== side) throw new Error('close the opposite side first');
      const total = pos.contracts + contracts;
      pos.entry = (pos.entry * pos.contracts + fill * contracts) / total;
      pos.contracts = total;
    } else this.positions[name] = { side, contracts, entry: fill, opened: now };
    this.marks[name] = price;
    this.funding(now);                       // start the funding clock at the first open
    this.balance -= fee;
    this.log.push([now, 'OPEN', name, side, contracts, r2(fill), r2(fee)]);
    return { fill, fee };
  }

  // close `contracts` of a position (all if omitted); returns realized P&L after fees, plus the fill
  reduce(name, contracts, price, now, reason = 'CLOSE') {
    const pos = this.positions[name], s = this.specs[name];
    const n = Math.min(contracts ?? pos.contracts, pos.contracts);
    const fill = this.fill(price, pos.side === 'short');
    const pnl = this.dir(pos.side) * n * s.contract_size * (fill - pos.entry);
    const fee = n * S.feePerContract;
    this.balance += pnl - fee;
    pos.contracts -= n;
    if (pos.contracts <= 0) { delete this.positions[name]; delete this.marks[name]; }
    this.log.push([now, reason, name, pos.side, n, r2(fill), r2(pnl - fee)]);
    return { net: pnl - fee, fill, fee, contracts: n };
  }
  close(name, price, now, reason = 'CLOSE') { return this.reduce(name, undefined, price, now, reason).net; }

  // ------------------------------------------------------------ the clock
  // Call on every poll. Marks positions, accrues funding, enforces margin. Returns liquidations made.
  onPrice(prices, now) {
    for (const [k, v] of Object.entries(prices)) if (this.positions[k] && v > 0) this.marks[k] = v;
    this.funding(now);
    const out = [];
    while (Object.keys(this.positions).length && this.equity() < this.requiredMargin(now)) {
      const names = Object.keys(this.positions);
      const worst = names.reduce((a, b) => this.unrealized(b) < this.unrealized(a) ? b : a);
      const reason = isIntraday(now) ? 'LIQUIDATED' : 'LIQUIDATED (overnight margin)';
      const r = this.reduce(worst, undefined, this.marks[worst], now, reason);
      out.push({ name: worst, reason, ...r });
    }
    return out;
  }

  funding(now) {
    const hour = Math.floor(now / HOUR) * HOUR;
    if (this.lastFundingHour == null) { this.lastFundingHour = hour; return; }
    while (this.lastFundingHour < hour) {
      this.lastFundingHour += HOUR;
      for (const [n, pos] of Object.entries(this.positions))  // longs pay when the rate is positive
        this.accrued += this.dir(pos.side) * this.notional(n) * this.specs[n].funding_rate;
      if (S.fundingSettleHours.includes(new Date(this.lastFundingHour).getUTCHours()) && this.accrued) {
        this.balance -= this.accrued;
        this.log.push([this.lastFundingHour, 'FUNDING', Math.round(-this.accrued * 1e4) / 1e4]);
        this.accrued = 0;
      }
    }
  }
}
