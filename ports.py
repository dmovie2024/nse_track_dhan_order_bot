"""Stable contracts between the bot's core and its adapters.

Nothing in this module knows about NSE or Dhan. Adapters translate vendor
payloads into ``Quote`` and expose only the ``Feed`` / ``Broker`` protocols.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Quote:
    symbol: str
    ltp: float
    pchange: float
    ts: str  # IST HH:MM:SS


class Feed(Protocol):
    def quotes(self, symbols: list[str]) -> list[Quote]: ...


class Broker(Protocol):
    def verify(self) -> bool: ...                                  # GET /v2/profile
    def buy(self, symbol: str, qty: int, price: float) -> str: ...  # returns orderId


class FeedError(RuntimeError):
    """Raised by a Feed after its retries are exhausted."""


class BrokerError(RuntimeError):
    """Raised when a broker request fails or is rejected."""
