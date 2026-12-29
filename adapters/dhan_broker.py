"""DhanHQ v2 Trading API adapter (profile + order placement only).

This is the ONLY module that knows Dhan URLs, headers or order JSON fields.
It deliberately never touches Dhan's paid Data/Market Quote API.
"""

from __future__ import annotations

import json
import logging
import math
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping

from ports import BrokerError

logger = logging.getLogger(__name__)

_DEFAULT_PROFILE_URL = "https://api.dhan.co/v2/profile"
_DEFAULT_ORDERS_URL = "https://api.dhan.co/v2/orders"
_DEFAULT_TIMEOUT = 8.0
_MASKED_TOKEN = "***MASKED***"


class DhanBroker:
    """Small DhanHQ v2 order client.

    The token is held privately, is never included in logs or exception text,
    and is sent only in the ``access-token`` request header.
    """

    def __init__(
        self,
        token: str,
        security_ids: Mapping[str, str] | None = None,
        client_id: str = "",
        *,
        profile_url: str = _DEFAULT_PROFILE_URL,
        orders_url: str = _DEFAULT_ORDERS_URL,
        http_timeout: float = _DEFAULT_TIMEOUT,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self._token = _unwrap_quoted(token)
        self._client_id = _unwrap_quoted(client_id)
        self._security_ids = {
            str(symbol).strip().upper(): str(security_id).strip()
            for symbol, security_id in (security_ids or {}).items()
        }
        self.profile_url = profile_url
        self.orders_url = orders_url
        try:
            timeout = float(http_timeout)
        except (TypeError, ValueError):
            timeout = _DEFAULT_TIMEOUT
        self.http_timeout = timeout if math.isfinite(timeout) and timeout > 0 else _DEFAULT_TIMEOUT
        self._open = opener or urllib.request.urlopen
        # Updated by buy() so the runner can log the broker's status string
        # without importing any Dhan-specific response schema.
        self.last_order_status = ""

    def __repr__(self) -> str:  # never expose the token through repr()
        return (
            f"DhanBroker(profile_url={self.profile_url!r}, "
            f"orders_url={self.orders_url!r}, token={_MASKED_TOKEN!r})"
        )

    def _headers(self) -> dict[str, str]:
        return {
            "access-token": self._token,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "nse-dip-buy-bot/0.2",
        }

    # --------------------------------------------------------------- verify
    def verify(self) -> bool:
        """GET /v2/profile. Returns False for any invalid-token/network error."""
        if not self._token:
            return False
        request = urllib.request.Request(
            self.profile_url,
            headers=self._headers(),
            method="GET",
        )
        try:
            with self._open(request, timeout=self.http_timeout) as response:
                response.read()
                status = _response_status(response)
                return 200 <= status < 300
        except urllib.error.HTTPError as exc:
            logger.warning("Dhan profile check failed with HTTP %s", exc.code)
            return False
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logger.warning("Dhan profile check failed: %s", _safe_error(exc, self._token))
            return False

    # ---------------------------------------------------------------- order
    def preview_order(self, symbol: str, qty: int, price: float) -> dict[str, Any]:
        """Return the exact JSON body that buy() would send (safe for dry-run logs)."""
        if not self._client_id:
            raise BrokerError(
                "Dhan client id is not configured (set CLIENT_CODE/TOKEN in Env Variables)"
            )
        security_id = self._security_id(symbol)
        quantity = int(qty)
        if quantity < 1:
            raise BrokerError(f"order quantity must be >= 1, got {qty}")
        order_price = round(float(price), 2)
        if not math.isfinite(order_price) or order_price <= 0:
            raise BrokerError(f"invalid order price: {price}")
        return {
            "dhanClientId": self._client_id,
            "securityId": security_id,
            "exchangeSegment": "NSE",
            "transactionType": "BUY",
            "quantity": quantity,
            "orderType": "LIMIT",
            "productType": "CNC",
            "price": order_price,
            "validity": "DAY",
            "disclosedQuantity": 0,
        }

    def buy(self, symbol: str, qty: int, price: float) -> str:
        """POST /v2/orders and return orderId. Never retries: avoids duplicates."""
        payload = self.preview_order(symbol, qty, price)
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.orders_url,
            data=body,
            headers=self._headers(),
            method="POST",
        )
        self.last_order_status = ""
        try:
            with self._open(request, timeout=self.http_timeout) as response:
                raw = response.read()
                http_status = _response_status(response)
        except urllib.error.HTTPError as exc:
            self.last_order_status = "REJECTED"
            detail = _dhan_error_detail(exc)
            raise BrokerError(
                f"Dhan order rejected HTTP {exc.code}{detail}"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self.last_order_status = "FAILED"
            raise BrokerError(
                f"Dhan order request failed: {_safe_error(exc, self._token)}"
            ) from None

        if not (200 <= http_status < 300):
            self.last_order_status = "REJECTED"
            raise BrokerError(f"Dhan order rejected HTTP {http_status}")

        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            self.last_order_status = "FAILED"
            raise BrokerError(
                f"Dhan order response was not valid JSON (HTTP {http_status})"
            ) from None

        if not isinstance(data, dict):
            self.last_order_status = "FAILED"
            raise BrokerError("Dhan order response was not a JSON object")

        order_id = data.get("orderId", data.get("order_id"))
        if order_id is None or str(order_id).strip() == "":
            self.last_order_status = str(data.get("orderStatus") or "FAILED")
            raise BrokerError(
                "Dhan order response missing orderId"
                f" (status={self.last_order_status})"
            )

        self.last_order_status = str(
            data.get("orderStatus") or data.get("status") or "SUBMITTED"
        )
        return str(order_id)

    def _security_id(self, symbol: str) -> str:
        key = str(symbol).strip().upper()
        security_id = self._security_ids.get(key)
        if not security_id:
            raise BrokerError(f"no Dhan security_id configured for {symbol}")
        return security_id


def _unwrap_quoted(value: Any) -> str:
    """Trim whitespace and surrounding quotes from env-panel values."""
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text


def _response_status(response: Any) -> int:
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        status = getcode() if callable(getcode) else None
    try:
        return int(status)
    except (TypeError, ValueError):
        return 0


def _dhan_error_detail(exc: urllib.error.HTTPError) -> str:
    """Extract Dhan errorCode/errorMessage (e.g. DH-911) without leaking headers."""
    try:
        raw = exc.read()
        if not raw:
            return ""
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    code = data.get("errorCode") or data.get("error_code") or ""
    message = data.get("errorMessage") or data.get("error_message") or data.get("message") or ""
    parts = [str(part).strip() for part in (code, message) if str(part).strip()]
    return f" ({': '.join(parts)})" if parts else ""


def _safe_error(exc: BaseException, token: str) -> str:
    text = f"{type(exc).__name__}: {exc}"
    if token:
        text = text.replace(token, _MASKED_TOKEN)
    return text
