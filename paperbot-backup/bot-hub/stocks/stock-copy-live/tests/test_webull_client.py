"""WebullClient against the real SDK classes with the network stubbed. Skipped if the SDK isn't installed."""
import io
import logging
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from webull.core.exception.exceptions import ClientException, ServerException
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False

import config  # noqa: E402
import webull_client as wc  # noqa: E402


class Resp:
    def __init__(self, body, code=200):
        self.body, self.status_code = body, code

    def json(self):
        return self.body


class Stub:
    def __init__(self, **fns):
        self.__dict__.update(fns)


@unittest.skipUnless(HAVE_SDK, "webull-openapi-python-sdk not installed")
class ClientTests(unittest.TestCase):
    def client(self):
        c = object.__new__(wc.WebullClient)
        c.account_id = "ACC1"
        self.sent = []
        c.trade = Stub(
            account_v2=Stub(
                get_account_balance=lambda a: Resp({
                    "total_net_liquidation_value": "512.40", "total_day_profit_loss": "-3.10",
                    "account_currency_assets": [{"currency": "USD", "cash_balance": "300", "settled_cash": "280.5",
                                                 "unsettled_cash": "19.5", "buying_power": "300"}]}),
                get_account_position=lambda a: Resp([
                    {"symbol": "PED", "quantity": "1.51057", "cost_price": "13.24", "last_price": "13.5",
                     "instrument_type": "EQUITY"},
                    {"symbol": "AAPL", "quantity": "1", "instrument_type": "OPTION"}])),
            order_v3=Stub(
                place_order=lambda a, orders: (self.sent.append(orders[0]) or
                                               Resp({"client_order_id": orders[0]["client_order_id"], "order_id": "OID9"})),
                get_order_detail=lambda a, coid: Resp({"combo_type": "NORMAL", "orders": [{
                    "client_order_id": coid, "order_id": "OID9", "status": "FILLED", "filled_quantity": "1.5",
                    "filled_price": "13.30", "total_quantity": "1.5", "entrust_type": "AMOUNT"}]}),
                cancel_order=lambda a, coid: Resp({})))
        c.data = Stub(market_data=Stub(get_snapshot=lambda s, cat: Resp(
            [{"symbol": s, "price": "13.40", "bid": "13.39", "ask": "13.41"}])))
        return c

    def test_amount_order_body(self):
        c = self.client()
        self.assertEqual(c.place("f4ab-1-b", "PED", "buy", amount=20), "OID9")
        o = self.sent[0]
        self.assertEqual((o["entrust_type"], o["order_type"], o["total_cash_amount"]), ("AMOUNT", "MARKET", "20.00"))
        self.assertEqual((o["time_in_force"], o["support_trading_session"], o["side"]), ("DAY", "CORE", "BUY"))
        self.assertEqual((o["combo_type"], o["instrument_type"], o["market"]), ("NORMAL", "EQUITY", "US"))
        self.assertNotIn("quantity", o)

    def test_limit_and_market_qty_bodies(self):
        c = self.client()
        c.place("x-b", "PED", "buy", qty=2, limit_price=10.0549)
        c.place("x-s1", "PED", "sell", qty="1.51057")
        self.assertEqual((self.sent[0]["entrust_type"], self.sent[0]["order_type"], self.sent[0]["quantity"],
                          self.sent[0]["limit_price"]), ("QTY", "LIMIT", "2", "10.05"))
        self.assertEqual((self.sent[1]["order_type"], self.sent[1]["quantity"], self.sent[1]["side"]),
                         ("MARKET", "1.51057", "SELL"))

    def test_parsing(self):
        c = self.client()
        b = c.balance()
        self.assertEqual((b["settled_cash"], b["unsettled_cash"], b["net_liq"], b["day_pnl"]), (280.5, 19.5, 512.4, -3.1))
        self.assertTrue(b["has_settled_field"])
        self.assertEqual(c.positions(), {"PED": {"qty": 1.51057, "qty_str": "1.51057", "cost": 13.24, "last": 13.5}})
        self.assertEqual(c.order("x")["status"], "FILLED")
        self.assertEqual(c.order("x")["filled_qty"], 1.5)
        self.assertEqual(c.quote("PED"), {"price": 13.4, "bid": 13.39, "ask": 13.41})

    def test_error_mapping(self):
        c = self.client()

        def boom(exc):
            def f(*a, **k):
                raise exc
            return f
        c.trade.order_v3.place_order = boom(ServerException("ORDER_REJECT", "not fractionable", 417, "r1"))
        with self.assertRaises(wc.OrderRejected) as e:
            c.place("x", "PED", "buy", amount=20)
        self.assertIn("not fractionable", str(e.exception))
        c.trade.order_v3.place_order = boom(ServerException("SYS", "oops", 500, "r2"))
        with self.assertRaises(wc.WebullError):
            c.place("x", "PED", "buy", amount=20)
        c.trade.order_v3.place_order = boom(ServerException("AUTH", "token", 401, "r3"))
        with self.assertRaises(wc.WebullError):
            c.place("x", "PED", "buy", amount=20)
        c.trade.order_v3.place_order = boom(ClientException("SDK.HttpError", "timed out"))
        with self.assertRaises(wc.WebullError):
            c.place("x", "PED", "buy", amount=20)
        c.trade.order_v3.get_order_detail = boom(ServerException("ORDER_NOT_FOUND", "order not exist", 404, "r4"))
        self.assertIsNone(c.order("missing"))

    def test_sdk_logs_silenced(self):
        buf = io.StringIO()
        root = logging.getLogger()
        h = logging.StreamHandler(buf)
        root.addHandler(h)
        try:
            wc._silence_sdk()
            logging.getLogger("webull.core.client").error("x-app-key: S3CR3T signed request dump")
        finally:
            root.removeHandler(h)
        self.assertNotIn("S3CR3T", buf.getvalue())

    def test_init_uses_sandbox_host_and_token_dir(self):
        import webull.data.data_client as dc
        import webull.trade.trade_client as tc
        seen = {}

        class FakeTrade:
            def __init__(self, api):
                seen["api"] = api
                seen["stream_logger_set"] = api._stream_logger_set
        old = (tc.TradeClient, dc.DataClient, config.WEBULL_APP_KEY, config.WEBULL_APP_SECRET,
               config.WEBULL_ENV, config.WEBULL_ACCOUNT_ID)
        tc.TradeClient, dc.DataClient = FakeTrade, lambda api: None
        config.WEBULL_APP_KEY, config.WEBULL_APP_SECRET = "k", "s"
        config.WEBULL_ENV, config.WEBULL_ACCOUNT_ID = "sandbox", "ACC"
        try:
            c = wc.WebullClient()
            from webull.core.endpoint.resolver_endpoint_request import ResolveEndpointRequest
            host = c.api._endpoint_resolver.resolve(ResolveEndpointRequest("us"))
            self.assertEqual(host, "api.sandbox.webull.com")
            self.assertEqual(c.api.get_token_dir(), config.WEBULL_TOKEN_DIR)
            self.assertTrue(seen["stream_logger_set"])
            self.assertEqual(c.account_id, "ACC")
        finally:
            (tc.TradeClient, dc.DataClient, config.WEBULL_APP_KEY, config.WEBULL_APP_SECRET,
             config.WEBULL_ENV, config.WEBULL_ACCOUNT_ID) = old

    def test_fmt(self):
        self.assertEqual(wc.fmt_qty(2.0), "2")
        self.assertEqual(wc.fmt_qty(1.510579), "1.51057")     # truncated, never rounded up
        self.assertEqual(wc.fmt_px(10.0549), "10.05")
        self.assertEqual(wc.fmt_px(0.51234), "0.5123")


if __name__ == "__main__":
    unittest.main()
