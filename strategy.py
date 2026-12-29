"""Pure dip-buy strategy: quotes -> decisions -> one optional order.

No file, network, clock or logging I/O lives here. Tests inject FakeFeed and
a recording broker; the production runner wires in the real adapters.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Sequence

from ports import Broker, Feed, Quote


@dataclass(frozen=True)
class WatchItem:
    symbol: str
    security_id: str
    target_price: float
    dip_pct: float
    portfolio_pct: float = 0.0
    series: str = "EQ"


@dataclass(frozen=True)
class LadderRow:
    from_pct: float
    to_pct: float
    qty: int


class Ladder:
    """v0.2 quantity ladder. Beta mode ignores it and always buys qty 1."""

    def __init__(self, rows: Iterable[LadderRow]) -> None:
        # Descending thresholds: -0.40, -0.60, -0.80, -1.00
        self.rows: tuple[LadderRow, ...] = tuple(
            sorted(rows, key=lambda row: row.from_pct, reverse=True)
        )

    def qty_for(self, pchange: float) -> int:
        """Pick the deepest threshold reached.

        A row applies when ``pchange <= row.from_pct``. Boundaries belong to
        the deeper row (e.g. exactly -0.60 buys 2, exactly -1.00 buys 4).
        If no ladder row matches, fall back to beta quantity 1.
        """
        chosen: LadderRow | None = None
        for row in self.rows:
            if pchange <= row.from_pct:
                chosen = row
        return chosen.qty if chosen is not None else 1


@dataclass(frozen=True)
class SymbolDecision:
    symbol: str
    quote: Quote | None
    target_price: float
    dip_pct: float
    decision: str
    reason: str
    qty: int | None = None
    selected: bool = False


@dataclass(frozen=True)
class StrategyResult:
    decisions: tuple[SymbolDecision, ...]
    candidate: SymbolDecision | None


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    qty: int
    price: float


@dataclass(frozen=True)
class OrderExecution:
    intent: OrderIntent
    order_id: str | None
    dry_run: bool


@dataclass(frozen=True)
class CycleResult:
    result: StrategyResult
    execution: OrderExecution | None = None


def is_eligible(quote: Quote, item: WatchItem) -> bool:
    """Both conditions are inclusive: pChange <= dip and ltp <= ceiling."""
    return quote.pchange <= item.dip_pct and quote.ltp <= item.target_price


def evaluate_quotes(
    quotes: Sequence[Quote],
    watchlist: Sequence[WatchItem],
    *,
    bought_symbols: Iterable[str] = (),
    orders_today: int = 0,
    max_orders_per_day: int = 1,
    use_ladder: bool = False,
    ladder: Ladder | None = None,
    min_qty: int = 1,
    max_value_per_order: float | None = None,
) -> StrategyResult:
    """Evaluate all watchlist rows and pick at most one order candidate.

    Picker: deepest pChange (most negative), then lower ltp/target_price, then
    earlier watchlist order. Guards are applied after the pick.
    """
    items = list(watchlist)
    quote_by_symbol: dict[str, Quote] = {}
    for quote in quotes:
        quote_by_symbol[str(quote.symbol).strip().upper()] = quote

    bought = {str(symbol).strip().upper() for symbol in bought_symbols}
    max_orders = max(0, int(max_orders_per_day))
    min_quantity = max(1, int(min_qty))

    decisions: list[SymbolDecision] = []
    eligible_indices: list[int] = []

    for item in items:
        symbol_key = str(item.symbol).strip().upper()
        symbol = item.symbol
        quote = quote_by_symbol.get(symbol_key)

        if symbol_key in bought:
            decisions.append(
                SymbolDecision(
                    symbol=symbol,
                    quote=quote,
                    target_price=item.target_price,
                    dip_pct=item.dip_pct,
                    decision="SKIP",
                    reason="already_bought_today",
                )
            )
            continue

        if quote is None:
            decisions.append(
                SymbolDecision(
                    symbol=symbol,
                    quote=None,
                    target_price=item.target_price,
                    dip_pct=item.dip_pct,
                    decision="SKIP",
                    reason="no_quote",
                )
            )
            continue

        dip_ok = quote.pchange <= item.dip_pct
        price_ok = quote.ltp <= item.target_price

        if not dip_ok or not price_ok:
            if not dip_ok and not price_ok:
                reason = "dip_and_price_not_met"
            elif not dip_ok:
                reason = "dip_not_met"
            else:
                reason = "price_above_target"
            decisions.append(
                SymbolDecision(
                    symbol=symbol,
                    quote=quote,
                    target_price=item.target_price,
                    dip_pct=item.dip_pct,
                    decision="SKIP",
                    reason=reason,
                )
            )
            continue

        if orders_today >= max_orders:
            decisions.append(
                SymbolDecision(
                    symbol=symbol,
                    quote=quote,
                    target_price=item.target_price,
                    dip_pct=item.dip_pct,
                    decision="SKIP",
                    reason="max_orders_per_day_reached",
                )
            )
            continue

        # Eligible; marked provisionally until the single winner is picked.
        eligible_indices.append(len(decisions))
        decisions.append(
            SymbolDecision(
                symbol=symbol,
                quote=quote,
                target_price=item.target_price,
                dip_pct=item.dip_pct,
                decision="SKIP",
                reason="eligible_pending_selection",
            )
        )

    candidate: SymbolDecision | None = None

    if eligible_indices:
        def pick_key(decision_index: int) -> tuple[float, float, int]:
            decision = decisions[decision_index]
            quote = decision.quote
            assert quote is not None
            if decision.target_price > 0:
                price_ratio = quote.ltp / decision.target_price
            else:
                price_ratio = float("inf")
            return (quote.pchange, price_ratio, decision_index)

        winner_index = min(eligible_indices, key=pick_key)
        for decision_index in eligible_indices:
            if decision_index != winner_index:
                decisions[decision_index] = replace(
                    decisions[decision_index],
                    decision="SKIP",
                    reason="not_deepest",
                    qty=None,
                    selected=False,
                )

        winner = decisions[winner_index]
        assert winner.quote is not None
        if use_ladder and ladder is not None:
            qty = int(ladder.qty_for(winner.quote.pchange))
        else:
            qty = 1

        blocked_reason: str | None = None
        if qty < min_quantity:
            blocked_reason = "below_min_qty"
        else:
            order_price = round(float(winner.quote.ltp), 2)
            order_value = order_price * qty
            if (
                max_value_per_order is not None
                and order_value > float(max_value_per_order)
            ):
                blocked_reason = "max_value_per_order_exceeded"

        if blocked_reason is not None:
            decisions[winner_index] = replace(
                winner,
                decision="SKIP",
                reason=blocked_reason,
                qty=None,
                selected=False,
            )
        else:
            winner = replace(
                winner,
                decision="BUY",
                reason="dip_and_price_met",
                qty=qty,
                selected=True,
            )
            decisions[winner_index] = winner
            candidate = winner

    return StrategyResult(decisions=tuple(decisions), candidate=candidate)


def execute_candidate(
    broker: Broker,
    candidate: SymbolDecision,
    *,
    dry_run: bool = False,
) -> OrderExecution:
    """Send the chosen candidate's order (or return the dry-run intent)."""
    if candidate.quote is None:
        raise ValueError("candidate has no quote")
    qty = int(candidate.qty if candidate.qty is not None else 1)
    price = round(float(candidate.quote.ltp), 2)
    intent = OrderIntent(symbol=candidate.symbol, qty=qty, price=price)
    if dry_run:
        return OrderExecution(intent=intent, order_id=None, dry_run=True)
    order_id = broker.buy(intent.symbol, intent.qty, intent.price)
    return OrderExecution(intent=intent, order_id=str(order_id), dry_run=False)


def run_once(
    feed: Feed,
    broker: Broker,
    watchlist: Sequence[WatchItem],
    *,
    bought_symbols: Iterable[str] = (),
    orders_today: int = 0,
    max_orders_per_day: int = 1,
    use_ladder: bool = False,
    ladder: Ladder | None = None,
    min_qty: int = 1,
    max_value_per_order: float | None = None,
    dry_run: bool = False,
) -> CycleResult:
    """Test-friendly one-cycle entry point using injected Feed and Broker.

    In dry-run mode the broker is never called. With dry_run=False, at most
    one call to ``broker.buy`` is made for the single selected candidate.
    """
    items = list(watchlist)
    quotes = feed.quotes([item.symbol for item in items])
    result = evaluate_quotes(
        quotes,
        items,
        bought_symbols=bought_symbols,
        orders_today=orders_today,
        max_orders_per_day=max_orders_per_day,
        use_ladder=use_ladder,
        ladder=ladder,
        min_qty=min_qty,
        max_value_per_order=max_value_per_order,
    )
    execution: OrderExecution | None = None
    if result.candidate is not None:
        execution = execute_candidate(
            broker,
            result.candidate,
            dry_run=dry_run,
        )
    return CycleResult(result=result, execution=execution)
