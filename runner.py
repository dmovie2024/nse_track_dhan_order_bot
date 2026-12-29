"""Clock window, poll loop and order-execution wiring for the bot."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from pathlib import Path
from typing import Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

from ports import Broker, Feed, Quote
from strategy import (
    Ladder,
    OrderIntent,
    StrategyResult,
    SymbolDecision,
    WatchItem,
    evaluate_quotes,
)

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class Config:
    poll_seconds: float = 30.0
    market_open: str = "09:15"
    market_close: str = "15:30"
    dry_run: bool = True
    max_orders_per_day: int = 1
    min_qty: int = 1
    http_timeout: float = 8.0
    http_retries: int = 3
    max_value_per_order: float = 25000.0
    capital_inr: float | None = None
    log_level: str = "INFO"
    static_ip_whitelisted: bool = True
    use_ladder: bool = False
    holidays: tuple[str, ...] = ()
    nse_base_url: str = "https://www.nseindia.in"
    nse_quote_url: str = (
        "https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
        "?functionName=getSymbolData&marketType=N&series={series}&symbol={symbol}"
    )
    dhan_profile_url: str = "https://api.dhan.co/v2/profile"
    dhan_orders_url: str = "https://api.dhan.co/v2/orders"


@dataclass(frozen=True)
class OrderSubmission:
    intent: OrderIntent
    request: dict
    order_id: str | None
    status: str
    dry_run: bool


@dataclass(frozen=True)
class PollOutcome:
    strategy: StrategyResult
    order: OrderSubmission | None = None


def parse_hhmm(value: str | dt_time) -> dt_time:
    if isinstance(value, dt_time):
        return value.replace(tzinfo=None)
    text = str(value).strip()
    parsed = dt_time.fromisoformat(text)
    return parsed.replace(tzinfo=None)


def _as_ist(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def is_market_open(
    now: datetime,
    market_open: str | dt_time,
    market_close: str | dt_time,
    holidays: Iterable[str] = (),
) -> bool:
    """NSE cash window: 09:15-15:30 IST, Mon-Fri, excluding holidays."""
    current = _as_ist(now)
    if current.weekday() >= 5:
        return False
    if current.date().isoformat() in set(holidays):
        return False
    open_time = parse_hhmm(market_open)
    close_time = parse_hhmm(market_close)
    current_time = current.time().replace(tzinfo=None)
    # The configured window endpoints are inclusive; 09:00-09:15 pre-open is out.
    return open_time <= current_time <= close_time


# --------------------------------------------------------------- trade state
def load_trades_state(path: str | Path, day: str) -> tuple[set[str], int]:
    """Read log/trades.jsonl and return (symbols bought on day, order count)."""
    trades_path = Path(path)
    if not trades_path.exists():
        return set(), 0
    bought: set[str] = set()
    orders = 0
    try:
        lines = trades_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set(), 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        if str(entry.get("date", "")) != day:
            continue
        status = str(entry.get("status", "")).strip().upper()
        if status in {"REJECTED", "FAILED", "DRY_RUN"}:
            continue
        symbol = str(entry.get("symbol", "")).strip().upper()
        if not symbol:
            continue
        bought.add(symbol)
        orders += 1
    return bought, orders


def append_trade(
    path: str | Path,
    *,
    day: str,
    ts: str,
    symbol: str,
    qty: int,
    price: float,
    order_id: str,
    status: str,
) -> None:
    """Append one placed-order record; durable state for restart safety."""
    trades_path = Path(path)
    trades_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "date": day,
        "ts": ts,
        "symbol": symbol,
        "qty": int(qty),
        "price": round(float(price), 2),
        "order_id": str(order_id),
        "status": str(status),
    }
    with trades_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


class Runner:
    def __init__(
        self,
        *,
        config: Config,
        feed: Feed,
        broker: Broker,
        watchlist: Sequence[WatchItem],
        ladder: Ladder | None = None,
        trades_path: str | Path = "log/trades.jsonl",
        logger: logging.Logger | None = None,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.feed = feed
        self.broker = broker
        self.watchlist = tuple(watchlist)
        self.ladder = ladder
        self.trades_path = Path(trades_path)
        self.logger = logger or logging.getLogger(__name__)
        self._now = now or (lambda: datetime.now(IST))
        self._sleep = sleep
        self._monotonic = monotonic
        self._holidays = frozenset(str(day) for day in config.holidays)

        self._trades_day: str | None = None
        self._bought_symbols: set[str] = set()
        self._orders_today = 0
        self._outside_logged_for: date | None = None

    # --------------------------------------------------------------- loop
    def run_forever(self) -> int:
        if not self._verify_token():
            self.logger.error("TOKEN_INVALID — stopping; no orders will be placed")
            return 1
        last_verify = self._monotonic()

        while True:
            now = _as_ist(self._now())

            if self._monotonic() - last_verify >= 3600.0:
                if not self._verify_token():
                    self.logger.error("TOKEN_INVALID — stopping; no orders will be placed")
                    return 1
                last_verify = self._monotonic()

            if not is_market_open(
                now,
                self.config.market_open,
                self.config.market_close,
                self._holidays,
            ):
                today = now.date()
                if self._outside_logged_for != today:
                    self.logger.info(
                        "MARKET_CLOSED now=%s IST — sleeping; no polls or orders outside %s-%s Mon-Fri",
                        now.strftime("%Y-%m-%d %H:%M:%S"),
                        self.config.market_open,
                        self.config.market_close,
                    )
                    self._outside_logged_for = today
                self._sleep(self._effective_poll_seconds())
                continue

            self._outside_logged_for = None
            try:
                self.poll_once(now=now)
            except Exception:
                # Keep the loop alive after any unexpected per-cycle error.
                self.logger.exception("POLL_ERROR unexpected error; continuing")

            self._sleep(self._effective_poll_seconds())

    def _verify_token(self) -> bool:
        try:
            return bool(self.broker.verify())
        except Exception as exc:  # verify is contractually bool, but stay safe
            self.logger.error(
                "TOKEN_VERIFY_ERROR error=%s", f"{type(exc).__name__}: {exc}"
            )
            return False

    def _effective_poll_seconds(self) -> float:
        base = float(self.config.poll_seconds)
        multiplier = float(getattr(self.feed, "poll_multiplier", 1.0) or 1.0)
        return max(0.01, base * multiplier)

    # --------------------------------------------------------------- poll
    def _state_for(self, day: str) -> tuple[set[str], int]:
        if self._trades_day != day:
            self._trades_day = day
            self._bought_symbols, self._orders_today = load_trades_state(
                self.trades_path, day
            )
        return set(self._bought_symbols), self._orders_today

    def poll_once(self, now: datetime | None = None) -> PollOutcome:
        current = _as_ist(now or self._now())
        ts = current.strftime("%H:%M:%S")
        day = current.strftime("%Y-%m-%d")

        bought, orders_today = self._state_for(day)
        quotes: list[Quote] = []
        handled_missing: set[str] = set()

        # One feed call per symbol so FeedError skips only that symbol.
        for item in self.watchlist:
            symbol_key = item.symbol.strip().upper()
            try:
                fetched = self.feed.quotes([item.symbol])
            except Exception as exc:
                handled_missing.add(symbol_key)
                self.logger.error(
                    "ts=%s symbol=%s ltp=NA pChange=NA target=%.2f dip=%.2f "
                    "decision=SKIP reason=feed_error error=%s",
                    ts,
                    item.symbol,
                    item.target_price,
                    item.dip_pct,
                    f"{type(exc).__name__}: {exc}",
                )
                continue

            if not fetched:
                handled_missing.add(symbol_key)
                self.logger.warning(
                    "ts=%s symbol=%s ltp=NA pChange=NA target=%.2f dip=%.2f "
                    "decision=SKIP reason=no_quote",
                    ts,
                    item.symbol,
                    item.target_price,
                    item.dip_pct,
                )
                continue

            quote = next(
                (
                    candidate
                    for candidate in fetched
                    if candidate.symbol.strip().upper() == symbol_key
                ),
                fetched[0],
            )
            quotes.append(quote)

        result = evaluate_quotes(
            quotes,
            self.watchlist,
            bought_symbols=bought,
            orders_today=orders_today,
            max_orders_per_day=self.config.max_orders_per_day,
            use_ladder=self.config.use_ladder,
            ladder=self.ladder,
            min_qty=self.config.min_qty,
            max_value_per_order=self.config.max_value_per_order,
        )

        for decision in result.decisions:
            if decision.quote is not None:
                self.logger.info(self._decision_line(decision))
            elif decision.symbol.strip().upper() not in handled_missing:
                self.logger.info(
                    "ts=%s symbol=%s ltp=NA pChange=NA target=%.2f dip=%.2f "
                    "decision=%s reason=%s",
                    ts,
                    decision.symbol,
                    decision.target_price,
                    decision.dip_pct,
                    decision.decision,
                    decision.reason,
                )

        submission: OrderSubmission | None = None
        if result.candidate is not None:
            submission = self._submit_candidate(result.candidate, ts=ts, day=day)

        return PollOutcome(strategy=result, order=submission)

    @staticmethod
    def _decision_line(decision: SymbolDecision) -> str:
        quote = decision.quote
        assert quote is not None
        line = (
            f"ts={quote.ts} symbol={decision.symbol} "
            f"ltp={quote.ltp:.2f} pChange={quote.pchange:.2f} "
            f"target={decision.target_price:.2f} dip={decision.dip_pct:.2f} "
            f"decision={decision.decision} reason={decision.reason}"
        )
        if decision.qty is not None:
            line += f" qty={decision.qty}"
        return line

    # -------------------------------------------------------------- order
    def _preview(self, intent: OrderIntent) -> dict:
        preview = getattr(self.broker, "preview_order", None)
        if callable(preview):
            return preview(intent.symbol, intent.qty, intent.price)
        # Test double / generic broker: no vendor-specific fields added here.
        return {
            "symbol": intent.symbol,
            "qty": intent.qty,
            "price": intent.price,
        }

    def _submit_candidate(
        self,
        candidate: SymbolDecision,
        *,
        ts: str,
        day: str,
    ) -> OrderSubmission:
        assert candidate.quote is not None
        intent = OrderIntent(
            symbol=candidate.symbol,
            qty=int(candidate.qty if candidate.qty is not None else 1),
            price=round(float(candidate.quote.ltp), 2),
        )
        try:
            payload = self._preview(intent)
        except Exception as exc:
            self.logger.error(
                "ORDER_FAILED ts=%s symbol=%s qty=%d price=%.2f request=null "
                "orderId=null status=REJECTED error=%s",
                ts,
                intent.symbol,
                intent.qty,
                intent.price,
                f"{type(exc).__name__}: {exc}",
            )
            return OrderSubmission(
                intent=intent,
                request={},
                order_id=None,
                status="REJECTED",
                dry_run=self.config.dry_run,
            )

        request_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))

        if self.config.dry_run:
            self.logger.info(
                "ORDER_DRY_RUN ts=%s symbol=%s qty=%d price=%.2f request=%s "
                "orderId=null status=DRY_RUN",
                ts,
                intent.symbol,
                intent.qty,
                intent.price,
                request_json,
            )
            return OrderSubmission(
                intent=intent,
                request=payload,
                order_id=None,
                status="DRY_RUN",
                dry_run=True,
            )

        if not self.config.static_ip_whitelisted:
            self.logger.error(
                "ORDER_BLOCKED ts=%s symbol=%s qty=%d price=%.2f request=%s "
                "orderId=null status=REJECTED reason=static_ip_not_whitelisted",
                ts,
                intent.symbol,
                intent.qty,
                intent.price,
                request_json,
            )
            return OrderSubmission(
                intent=intent,
                request=payload,
                order_id=None,
                status="REJECTED",
                dry_run=False,
            )

        self.logger.info(
            "ORDER_ATTEMPT ts=%s symbol=%s qty=%d price=%.2f request=%s",
            ts,
            intent.symbol,
            intent.qty,
            intent.price,
            request_json,
        )
        try:
            order_id = self.broker.buy(intent.symbol, intent.qty, intent.price)
        except Exception as exc:
            status = str(getattr(self.broker, "last_order_status", "") or "REJECTED")
            self.logger.error(
                "ORDER_FAILED ts=%s symbol=%s qty=%d price=%.2f request=%s "
                "orderId=null status=%s error=%s",
                ts,
                intent.symbol,
                intent.qty,
                intent.price,
                request_json,
                status,
                f"{type(exc).__name__}: {exc}",
            )
            return OrderSubmission(
                intent=intent,
                request=payload,
                order_id=None,
                status=status,
                dry_run=False,
            )

        order_id = str(order_id)
        status = str(getattr(self.broker, "last_order_status", "") or "SUBMITTED")
        self.logger.info(
            "ORDER_PLACED ts=%s symbol=%s qty=%d price=%.2f request=%s "
            "orderId=%s status=%s",
            ts,
            intent.symbol,
            intent.qty,
            intent.price,
            request_json,
            order_id,
            status,
        )

        # Update in-memory guard first, then persist for restart safety.
        symbol_key = intent.symbol.strip().upper()
        self._trades_day = day
        self._bought_symbols.add(symbol_key)
        self._orders_today += 1
        try:
            append_trade(
                self.trades_path,
                day=day,
                ts=ts,
                symbol=intent.symbol,
                qty=intent.qty,
                price=intent.price,
                order_id=order_id,
                status=status,
            )
        except OSError as exc:
            self.logger.error(
                "TRADE_LOG_FAILED ts=%s symbol=%s orderId=%s error=%s",
                ts,
                intent.symbol,
                order_id,
                f"{type(exc).__name__}: {exc}",
            )

        return OrderSubmission(
            intent=intent,
            request=payload,
            order_id=order_id,
            status=status,
            dry_run=False,
        )
