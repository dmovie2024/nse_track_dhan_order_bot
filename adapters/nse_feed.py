"""Unofficial NSE GetQuoteApi adapter.

This is the ONLY module that knows NSE URLs, response JSON keys, cookies or
throttling behaviour. Everything it returns is a ``ports.Quote``.

The endpoint is the NextApi GetQuoteApi snapshot used by the NSE site. It is
undocumented, server-cached and may change or block without notice.
"""

from __future__ import annotations

import http.cookiejar
import json
import logging
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from ports import FeedError, Quote

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

_BACKOFF_SECONDS = (1.0, 3.0, 9.0)
_DEFAULT_TIMEOUT = 8.0
_MIN_REQUEST_INTERVAL_SECONDS = 30.0
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class NseFeed:
    """Fetches NSE quote snapshots with a reusable cookie jar and retries."""

    def __init__(
        self,
        base_url: str = "https://www.nseindia.in",
        quote_url: str = (
            "https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
            "?functionName=getSymbolData&marketType=N&series={series}&symbol={symbol}"
        ),
        http_timeout: float = _DEFAULT_TIMEOUT,
        http_retries: int = 3,
        *,
        series_by_symbol: Mapping[str, str] | None = None,
        default_series: str = "EQ",
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.quote_url = quote_url
        self.http_timeout = _valid_timeout(http_timeout)
        self.http_retries = max(0, int(http_retries))
        self._default_series = _normalize_series(default_series, "EQ")
        self._series_by_symbol = {
            str(symbol).strip().upper(): _normalize_series(series, self._default_series)
            for symbol, series in (series_by_symbol or {}).items()
            if str(symbol).strip()
        }
        self._sleep = sleep
        self._now = now or (lambda: datetime.now(IST))
        self._monotonic = monotonic
        # Cache key is (symbol, series) because the series comes per watchlist row.
        self._last_quotes: dict[tuple[str, str], tuple[float, Quote]] = {}

        self._cookies = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookies)
        )
        self._warmed = False
        # Doubles on every 429; the runner multiplies its poll interval by this.
        self._poll_multiplier = 1.0

    @property
    def poll_multiplier(self) -> float:
        return self._poll_multiplier

    def effective_poll_seconds(self, base_poll_seconds: float) -> float:
        return float(base_poll_seconds) * self._poll_multiplier

    def quotes(self, symbols: list[str]) -> list[Quote]:
        """Return one Quote per requested symbol.

        Raises ``FeedError`` if a symbol still fails after all retries. The
        runner calls this per symbol so one failure only skips that symbol.
        """
        result: list[Quote] = []
        for symbol in symbols:
            result.append(self._quote_one(str(symbol).strip().upper()))
        return result

    # ------------------------------------------------------------------ HTTP
    def _headers(self, *, accept: str) -> dict[str, str]:
        return {
            "User-Agent": _USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{self.base_url}/",
            "Connection": "close",
        }

    def _open(self, request: urllib.request.Request) -> Any:
        # The timeout is always explicitly supplied, never left unset.
        return self._opener.open(request, timeout=self.http_timeout)

    def _reset_cookies(self) -> None:
        try:
            self._cookies.clear()
        except Exception:  # pragma: no cover - defensive across Python versions
            for cookie in list(self._cookies):
                try:
                    self._cookies.clear(cookie.domain, cookie.path, cookie.name)
                except Exception:
                    pass

    def _warm_up_once(self) -> None:
        request = urllib.request.Request(
            self.base_url,
            headers=self._headers(
                accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
            method="GET",
        )
        with self._open(request) as response:
            response.read()
        self._warmed = True

    def _rewarm(self) -> None:
        self._warmed = False
        self._reset_cookies()
        self._warm_up_once()

    def _series_for(self, symbol: str) -> str:
        return self._series_by_symbol.get(symbol, self._default_series)

    def _quote_url_for(self, symbol: str, series: str) -> str:
        encoded_symbol = urllib.parse.quote(symbol, safe="")
        encoded_series = urllib.parse.quote(series, safe="")
        if "{series}" in self.quote_url:
            return self.quote_url.format(
                symbol=encoded_symbol,
                series=encoded_series,
            )
        url = self.quote_url.format(symbol=encoded_symbol)
        # Backward compatibility for an old literal URL: watchlist series still wins.
        return re.sub(
            r"([?&]series=)[^&]*",
            lambda match: f"{match.group(1)}{encoded_series}",
            url,
            count=1,
        )

    def _request_quote_json(self, symbol: str, series: str) -> Any:
        url = self._quote_url_for(symbol, series)
        request = urllib.request.Request(
            url,
            headers=self._headers(accept="application/json, text/plain, */*"),
            method="GET",
        )
        with self._open(request) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8"))

    def _fetch_quote_json(self, symbol: str, series: str) -> Any:
        try:
            return self._request_quote_json(symbol, series)
        except urllib.error.HTTPError as exc:
            if exc.code not in (401, 403):
                raise
            # Cookies can expire/rotate; warm a fresh session and retry once
            # within this attempt before consuming a backoff retry.
            self._rewarm()
            return self._request_quote_json(symbol, series)

    def _note_rate_limit(self) -> None:
        self._poll_multiplier *= 2.0
        logger.warning(
            "NSE returned 429; doubling poll interval multiplier to %.1fx",
            self._poll_multiplier,
        )

    @staticmethod
    def _backoff(attempt_index: int) -> float:
        return _BACKOFF_SECONDS[min(attempt_index, len(_BACKOFF_SECONDS) - 1)]

    # ----------------------------------------------------------------- quotes
    def _quote_one(self, symbol: str) -> Quote:
        if not symbol:
            raise FeedError("empty symbol")
        series = self._series_for(symbol)
        cache_key = (symbol, series)
        # NSE snapshots are server-cached: never ask for the same symbol more
        # than once per 30 seconds, even if a caller polls faster.
        cached = self._last_quotes.get(cache_key)
        if cached is not None:
            fetched_at, cached_quote = cached
            if self._monotonic() - fetched_at < _MIN_REQUEST_INTERVAL_SECONDS:
                return cached_quote
        last_error: BaseException | None = None
        for attempt in range(self.http_retries + 1):
            try:
                if not self._warmed:
                    self._warm_up_once()
                payload = self._fetch_quote_json(symbol, series)
                quote = self._parse_quote(symbol, payload)
                self._last_quotes[cache_key] = (self._monotonic(), quote)
                return quote
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code == 429:
                    self._note_rate_limit()
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                last_error = exc

            if attempt < self.http_retries:
                self._sleep(self._backoff(attempt))

        raise FeedError(
            f"NSE quote failed for {symbol} after {self.http_retries} retries: "
            f"{type(last_error).__name__}: {last_error}"
        )

    def _parse_quote(self, symbol: str, payload: Any) -> Quote:
        if not isinstance(payload, dict):
            raise ValueError("NSE quote payload is not a JSON object")

        sources = _quote_sources(payload)

        ltp_raw = _first_in_sources(
            sources,
            keys=("lastPrice", "ltp", "lastTradedPrice", "last"),
        )
        if ltp_raw is None:
            raise ValueError(f"NSE quote for {symbol} has no last price")
        ltp = _as_float(ltp_raw, "ltp")

        pchange_raw = _first_in_sources(
            sources,
            keys=("pChange", "pchange", "changePercent", "changePct"),
        )
        if pchange_raw is not None:
            pchange = _as_float(pchange_raw, "pChange")
        else:
            prev_raw = _first_in_sources(
                sources,
                keys=(
                    "previousClose",
                    "prevClose",
                    "basePrice",
                    "closePrice",
                    "close",
                ),
            )
            if prev_raw is None:
                raise ValueError(f"NSE quote for {symbol} has no pChange")
            previous_close = _as_float(prev_raw, "previousClose")
            if previous_close == 0:
                raise ValueError(f"NSE quote for {symbol} has zero previous close")
            pchange = (ltp - previous_close) / previous_close * 100.0

        if ltp <= 0 or not math.isfinite(ltp) or not math.isfinite(pchange):
            raise ValueError(f"NSE quote for {symbol} contains invalid numbers")

        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=IST)
        else:
            now = now.astimezone(IST)

        return Quote(
            symbol=symbol,
            ltp=ltp,
            pchange=pchange,
            ts=now.strftime("%H:%M:%S"),
        )


def _normalize_series(value: Any, fallback: str) -> str:
    text = str(value or "").strip().upper()
    return text or fallback


def _valid_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    if not math.isfinite(timeout) or timeout <= 0:
        return _DEFAULT_TIMEOUT
    return timeout


def _quote_sources(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect candidate dicts in priority order for current and old shapes.

    The live NextApi shape is:
        {"equityResponse": [{"orderBook": {"lastPrice": ...},
                             "metaData": {"pChange": ..., ...},
                             "tradeInfo": {...}, "priceInfo": {...}}]}
    LTP lives in orderBook/tradeInfo, while pChange lives in metaData. The
    old quote-equity shape (priceInfo.lastPrice / priceInfo.pChange) is kept
    as a fallback so cached/older payloads still parse.
    """
    sources: list[dict[str, Any]] = []

    def add(value: Any) -> None:
        if isinstance(value, dict):
            sources.append(value)

    equity_rows = payload.get("equityResponse")
    if isinstance(equity_rows, dict):
        equity_rows = [equity_rows]
    if isinstance(equity_rows, list) and equity_rows:
        row = equity_rows[0]
        if isinstance(row, dict):
            add(row.get("orderBook"))
            add(row.get("metaData"))
            add(row.get("tradeInfo"))
            add(row.get("priceInfo"))
            add(row)

    # Older /api/quote-equity shape and nested data fallbacks.
    add(payload.get("priceInfo"))
    if isinstance(payload.get("data"), dict):
        nested = payload["data"]
        if isinstance(nested.get("orderBook"), dict):
            add(nested.get("orderBook"))
        if isinstance(nested.get("metaData"), dict):
            add(nested.get("metaData"))
        if isinstance(nested.get("priceInfo"), dict):
            add(nested.get("priceInfo"))
        add(nested)
    add(payload)

    return sources


def _first_in_sources(
    sources: list[dict[str, Any]],
    *,
    keys: tuple[str, ...],
) -> Any:
    for source in sources:
        for key in keys:
            if key in source and source[key] is not None:
                value = source[key]
                if isinstance(value, str) and not value.strip():
                    continue
                return value
    return None


def _as_float(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"invalid {field}")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("%", "")
        number = float(cleaned)
    else:
        raise ValueError(f"invalid {field}")
    if not math.isfinite(number):
        raise ValueError(f"invalid {field}")
    return number
