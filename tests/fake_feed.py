"""In-memory Feed and Broker doubles: no network, no token, no money."""

from __future__ import annotations

from typing import Iterable, Mapping, Sequence

from ports import Quote


class FakeFeed:
    """Returns hand-written Quote objects from a dict keyed by symbol."""

    def __init__(self, quotes: Mapping[str, Quote] | Iterable[Quote] | None = None):
        if quotes is None:
            self._quotes: dict[str, Quote] = {}
        elif isinstance(quotes, Mapping):
            self._quotes = {
                str(symbol).strip().upper(): quote
                for symbol, quote in quotes.items()
            }
        else:
            self._quotes = {
                str(quote.symbol).strip().upper(): quote for quote in quotes
            }
        self.requested: list[list[str]] = []

    def quotes(self, symbols: list[str]) -> list[Quote]:
        self.requested.append(list(symbols))
        result: list[Quote] = []
        for symbol in symbols:
            quote = self._quotes.get(str(symbol).strip().upper())
            if quote is not None:
                result.append(quote)
        return result


class RecordingBroker:
    """Records (symbol, qty, price) buy calls and returns a fake orderId."""

    def __init__(self, verify_result: bool = True):
        self.orders: list[tuple[str, int, float]] = []
        self.calls = self.orders  # convenient alias
        self.verify_calls = 0
        self.verify_result = verify_result
        self.last_order_status = ""

    def verify(self) -> bool:
        self.verify_calls += 1
        return self.verify_result

    def buy(self, symbol: str, qty: int, price: float) -> str:
        self.orders.append((symbol, qty, price))
        self.last_order_status = "SUBMITTED"
        return f"FAKE-{len(self.orders)}"

    def preview_order(self, symbol: str, qty: int, price: float) -> dict:
        return {
            "symbol": symbol,
            "quantity": qty,
            "price": round(float(price), 2),
            "orderType": "LIMIT",
            "productType": "CNC",
            "transactionType": "BUY",
            "validity": "DAY",
        }
