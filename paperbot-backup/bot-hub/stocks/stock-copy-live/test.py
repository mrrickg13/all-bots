from webull.core.client import ApiClient
from webull.trade.trade_client import TradeClient

api_client = ApiClient("286013d1b1f60fd2fdef2bb03c1d71a2", "8590737576de866f884a98103440b1b8", "us")
api_client.add_endpoint("us", "api.sandbox.webull.com")
trade_client = TradeClient(api_client)

# Retrieve account list to verify connection
res = trade_client.account_v2.get_account_list()
print(res.json())
