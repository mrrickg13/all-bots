"""Thin wrapper around Webull's official OpenAPI Python SDK.

Everything Webull-specific lives here, so WebullBroker (broker.py) can be tested
against a fake with the same methods. All numbers come back as floats.

Field names follow developer.webull.com (Oct 2026):
  balance   -> account_currency_assets[].settled_cash / unsettled_cash / buying_power
  positions -> [{symbol, quantity, cost_price, last_price, instrument_type}]
  order     -> orders[0].status in PENDING|SUBMITTED|PARTIAL_FILLED|FILLED|CANCELLED|FAILED
  snapshot  -> [{symbol, price, bid, ask}]

Secrets: the App Key/Secret are passed to the SDK and never printed. The SDK's own
loggers are silenced because on errors they dump the whole signed request.
"""
import logging
import math

import config


class WebullError(Exception):
    """Transient: network, 5xx, token problems. Safe to retry with the same client_order_id."""


class OrderRejected(Exception):
    """Webull refused the order (4xx business error). Retrying the same order won't help."""

    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code, self.msg = str(code), str(msg)


def _f(v, default=0.0):
    try:
        return float(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def fmt_qty(q):
    """Quantity as a string Webull accepts: whole shares as ints, fractions truncated to 5 dp."""
    if abs(q - round(q)) < 1e-9:
        return str(int(round(q)))
    return f"{math.floor(q * 1e5) / 1e5:.5f}".rstrip("0").rstrip(".")


def fmt_px(p):
    return f"{p:.2f}" if p >= 1 else f"{p:.4f}"


def _silence_sdk():
    for name in ("webull", "webull.core", "webull.trade", "webull.data"):
        lg = logging.getLogger(name)
        lg.handlers[:] = [logging.NullHandler()]
        lg.setLevel(logging.CRITICAL + 1)
        lg.propagate = False


class WebullClient:
    def __init__(self):
        if not (config.WEBULL_APP_KEY and config.WEBULL_APP_SECRET):
            raise WebullError("WEBULL_APP_KEY / WEBULL_APP_SECRET missing in .env")
        try:
            from webull.core.client import ApiClient
            from webull.data.data_client import DataClient
            from webull.trade.trade_client import TradeClient
        except ImportError as e:
            raise WebullError("Webull SDK not installed: pip install webull-openapi-python-sdk") from e
        _silence_sdk()
        api = ApiClient(config.WEBULL_APP_KEY, config.WEBULL_APP_SECRET, config.WEBULL_REGION)
        api._stream_logger_set = True        # stop TradeClient adding stdout + webull_trade_sdk.log loggers
        api._file_logger_set = True
        if config.WEBULL_ENV == "sandbox":
            api.add_endpoint(config.WEBULL_REGION, "api.sandbox.webull.com")
        api.set_token_dir(config.WEBULL_TOKEN_DIR)
        self.api = api
        # TradeClient() creates/loads the 2FA token. On the live account the first run
        # waits (up to 5 min) for you to approve it in the Webull app.
        self.trade = self._call(TradeClient, api, raw=True)
        self.data = DataClient(api)
        self.account_id = config.WEBULL_ACCOUNT_ID or self._first_account()

    # ------------------------------------------------------------ plumbing
    def _call(self, fn, *a, raw=False, **kw):
        from webull.core.exception.exceptions import ClientException, ServerException
        try:
            res = fn(*a, **kw)
        except ServerException as e:
            status = e.get_http_status() or 0
            if 400 <= status < 500 and status not in (401, 429):
                raise OrderRejected(e.get_error_code(), e.get_error_msg()) from None
            raise WebullError(f"HTTP {status} {e.get_error_code()}: {e.get_error_msg()}") from None
        except ClientException as e:
            raise WebullError(f"{e.get_error_code()}: {e.get_error_msg()}") from None
        except Exception as e:   # requests/timeouts etc.
            raise WebullError(f"{type(e).__name__}: {e}") from None
        if raw:
            return res
        if getattr(res, "status_code", 200) != 200:
            raise WebullError(f"HTTP {res.status_code}")
        return res.json()

    def _first_account(self):
        accts = self._call(self.trade.account_v2.get_account_list) or []
        if isinstance(accts, dict):
            accts = accts.get("data") or accts.get("accounts") or []
        if not accts:
            raise WebullError("no Webull accounts returned; set WEBULL_ACCOUNT_ID")
        return accts[0]["account_id"]

    def accounts(self):
        return self._call(self.trade.account_v2.get_account_list)

    # ------------------------------------------------------------ account
    def balance(self):
        b = self._call(self.trade.account_v2.get_account_balance, self.account_id) or {}
        usd = next((c for c in b.get("account_currency_assets") or [] if c.get("currency") == "USD"), {})
        return {
            "settled_cash": _f(usd.get("settled_cash"), _f(b.get("total_cash_balance"))),
            "unsettled_cash": _f(usd.get("unsettled_cash")),
            "cash_balance": _f(usd.get("cash_balance"), _f(b.get("total_cash_balance"))),
            "buying_power": _f(usd.get("buying_power")),
            "net_liq": _f(b.get("total_net_liquidation_value")),
            "day_pnl": _f(b.get("total_day_profit_loss")),
            "has_settled_field": "settled_cash" in usd,
        }

    def positions(self):
        """{symbol: {'qty', 'qty_str', 'cost', 'last'}} for stock positions."""
        rows = self._call(self.trade.account_v2.get_account_position, self.account_id) or []
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("holdings") or []
        out = {}
        for r in rows:
            if r.get("instrument_type", "EQUITY") != "EQUITY":
                continue
            out[r["symbol"]] = {"qty": _f(r.get("quantity")), "qty_str": str(r.get("quantity")),
                                "cost": _f(r.get("cost_price")), "last": _f(r.get("last_price"))}
        return out

    # ------------------------------------------------------------ quotes
    def quote(self, symbol):
        """{'price','bid','ask'} or None if Webull won't quote it (no data permission etc.)."""
        try:
            rows = self._call(self.data.market_data.get_snapshot, symbol, "US_STOCK")
        except OrderRejected:
            return None
        if isinstance(rows, dict):
            rows = rows.get("data") or []
        r = next((x for x in rows or [] if x.get("symbol") == symbol), None)
        if not r or not _f(r.get("price")):
            return None
        return {"price": _f(r.get("price")), "bid": _f(r.get("bid")), "ask": _f(r.get("ask"))}

    # ------------------------------------------------------------ orders
    def place(self, client_order_id, symbol, side, *, amount=None, qty=None, limit_price=None):
        """Regular-hours DAY order. amount=$ -> AMOUNT market order; qty -> QTY (limit if limit_price)."""
        o = {"combo_type": "NORMAL", "client_order_id": client_order_id, "symbol": symbol,
             "instrument_type": "EQUITY", "market": "US", "side": side.upper(),
             "time_in_force": "DAY", "support_trading_session": "CORE"}
        if amount is not None:
            o.update(entrust_type="AMOUNT", order_type="MARKET", total_cash_amount=f"{amount:.2f}")
        else:
            o.update(entrust_type="QTY", quantity=qty if isinstance(qty, str) else fmt_qty(qty))
            if limit_price:
                o.update(order_type="LIMIT", limit_price=fmt_px(limit_price))
            else:
                o.update(order_type="MARKET")
        res = self._call(self.trade.order_v3.place_order, self.account_id, [o]) or {}
        return res.get("order_id") or ""

    def order(self, client_order_id):
        """Normalized order state, or None if Webull has no order with this id."""
        try:
            res = self._call(self.trade.order_v3.get_order_detail, self.account_id, client_order_id)
        except OrderRejected as e:
            if "NOT_FOUND" in e.code.upper() or "not exist" in e.msg.lower() or "not found" in e.msg.lower():
                return None
            raise
        items = (res or {}).get("orders") or []
        if not items:
            return None
        it = items[0]
        return {"status": it.get("status", ""), "order_id": it.get("order_id", ""),
                "filled_qty": _f(it.get("filled_quantity")), "filled_price": _f(it.get("filled_price")),
                "total_qty": _f(it.get("total_quantity")), "entrust_type": it.get("entrust_type", "")}

    def cancel(self, client_order_id):
        self._call(self.trade.order_v3.cancel_order, self.account_id, client_order_id)
