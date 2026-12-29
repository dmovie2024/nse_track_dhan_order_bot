# AGENTS.md — NSE Dip-Buy Bot (DhanHQ v2)

Context for coding agents working in this repository. Read this before changing code.

---

## 1. Purpose and hard constraints

This is a Python dip-buy bot for NSE equity CNC orders:

- Polls `watchlist.csv` during the NSE cash session.
- Uses the unofficial NSE NextApi quote snapshot for prices.
- Buys **at most one symbol per cycle/day** through the DhanHQ v2 Trading API.
- Defaults to **dry-run**, so it logs orders without sending them.

Non-negotiable constraints:

1. **Python 3.11+ standard library only.** Do not add pip packages. Allowed examples: `urllib.request`, `http.cookiejar`, `json`, `csv`, `configparser`, `logging`, `dataclasses`, `zoneinfo`, `unittest`.
2. **No Dhan Data/Market Quote API.** Dhan's `/v2/marketfeed/quote` costs ₹499 + GST/month and is explicitly out of scope. Only `/v2/profile` and `/v2/orders` are used. Running cost target is ₹0/month.
3. **Dry-run must stay the safe default.** `dry_run=true` sends no orders and writes no trade records.
4. **Never log or commit the access token.** `.env` is gitignored. Logging has a mask filter. Token appears only in the Dhan `access-token` request header.
5. **One order per symbol per day and `max_orders_per_day` (beta default 1)** must survive process restarts via `log/trades.jsonl`.
6. **Do not ask the user to re-derive settled assumptions.** Where the real world differs from a naive reading, follow the notes below.

---

## 2. Settled assumptions

| Naive reading | Reality |
|---|---|
| NSE has a stable REST API | No. `NextApi/apiClient/GetQuoteApi` is the site's internal snapshot call — undocumented, server-cached, no SLA. |
| Quotes are realtime | Snapshot per request. Respect max 1 request per symbol per 30 seconds. |
| Dhan quotes are free too | Dhan Trading API (profile/orders) is ₹0; Dhan Data/Market Quote API is paid and must not be coded against. |
| Negative `pChange` alone means buy | `pChange` is vs previous close and is only the dip half. The `ltp <= target_price` ceiling is the other half. |
| Quantity comes from target price | Quantity is fixed `1` in beta, or from `ladder.csv` only in v0.2 mode. Target price only sets the ceiling. |

---

## 3. Change containment (most important architectural rule)

Adapters return project dataclasses/strings, never raw vendor dicts to the core. `runner.py` must never read vendor JSON keys such as `equityResponse`, `orderBook`, `metaData`, `lastPrice`, or Dhan response fields.

| If this breaks | Edit only this | Never touch |
|---|---|---|
| NSE URL, response JSON keys, cookies, throttling | `adapters/nse_feed.py` (and URL values in `config.ini`) | `ports.py`, `strategy.py`, `runner.py` |
| Dhan order fields, headers, status strings | `adapters/dhan_broker.py` | `strategy.py`, `runner.py` |
| When to buy / picker / tie-breaks | `strategy.py` | both adapters |
| How much to buy | `strategy.py` + `ladder.csv` (and `use_ladder` config) | both adapters |
| Switch price source | new adapter implementing `Feed` + config wiring in `main.py` | `strategy.py` |

`runner.py` may log an adapter-provided order preview dict as opaque JSON, but must not inspect vendor-specific fields.

---

## 4. File map

```text
config.ini                  # bot settings, endpoints, guards, file paths
watchlist.csv               # human-edited symbols, security IDs, NSE series, targets, dip thresholds
ladder.csv                  # v0.2 qty ladder; ignored unless use_ladder=true
.env                        # local secrets, never committed
.env.example                # safe credential template
.gitignore                  # ignores .env, __pycache__, log/
ports.py                    # Quote, Feed, Broker Protocols, FeedError, BrokerError
adapters/__init__.py        # package marker
adapters/nse_feed.py        # ONLY code with NSE URLs, JSON keys, cookie/throttle logic
adapters/dhan_broker.py     # ONLY code with Dhan URLs, headers, order payload fields
strategy.py                 # pure decision logic + test-friendly run_once/execute_candidate
runner.py                   # market clock, poll loop, guards, persistence, log execution
main.py                     # entrypoint, config/CSV/env loaders, logging setup, CLI
tests/fake_feed.py          # FakeFeed, RecordingBroker
tests/test_trigger.py       # offline unittest suite
log/bot.log                 # runtime log, generated
log/trades.jsonl            # order state for restart safety, generated
README.md                   # user setup/run documentation
AGENTS.md                   # this file
```

---

## 5. Stable contract — `ports.py`

Do not casually change these shapes:

```python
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
```

Also defined there:

- `FeedError(RuntimeError)` — raised by feed after retries
- `BrokerError(RuntimeError)` — raised by broker on rejection/failure

The runner calls `feed.quotes([symbol])` one symbol at a time so a `FeedError` skips only that symbol, not the remaining watchlist or the loop.

---

## 6. Configuration and data files

### `config.ini`

Sections: `[bot]`, `[nse]`, `[dhan]`. Paths in config are resolved relative to the config file directory.

Important `[bot]` keys and defaults:

| Key | Default | Meaning |
|---|---|---|
| `poll_seconds` | `30` | Normal poll interval; multiplied when feed sees 429 |
| `market_open` | `09:15` | IST, inclusive; pre-open 09:00–09:15 is ignored |
| `market_close` | `15:30` | IST, inclusive |
| `dry_run` | `true` | Log orders, send nothing |
| `max_orders_per_day` | `1` | Global daily order cap |
| `min_qty` | `1` | Minimum allowed order qty |
| `max_value_per_order` | `25000` | ₹ ceiling: `round(ltp, 2) * qty <= max` |
| `capital_inr` | blank/None | Parsed optional value; currently informational |
| `static_ip_whitelisted` | `true` | If false, live order submission is blocked locally |
| `http_timeout` | `8` | Seconds, never unset in adapters |
| `http_retries` | `3` | Feed retries; backoff 1s/3s/9s |
| `log_level` | `INFO` | Standard logging level |
| `use_ladder` | `false` | `false` = beta qty 1; `true` = v0.2 ladder |
| `holidays` | empty | Comma/space-separated `YYYY-MM-DD` exchange holidays |
| `watchlist_file` | `watchlist.csv` | Relative to config file |
| `ladder_file` | `ladder.csv` | Loaded only when `use_ladder=true` |
| `trades_file` | `log/trades.jsonl` | Restart-safe order state |
| `log_file` | `log/bot.log` | Log destination |
| `env_file` | `.env` | Credential file |

### `[nse]` endpoints

Currently configured to the live NextApi endpoint provided by the user:

```ini
base_url = https://www.nseindia.in
quote_url = https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData&marketType=N&series={series}&symbol={symbol}
```

**Series handling:** `{series}` and `{symbol}` are filled per row from `watchlist.csv`. Use `EQ` for ordinary equities (`RELIANCE`, `TCS`) and `RR` for REITs (`EMBASSY`). `main.load_watchlist` stores `WatchItem.series`; `main.main` passes `{item.symbol: item.series}` to `NseFeed(series_by_symbol=...)`. `NseFeed._quote_url_for` formats the URL and also overrides a legacy literal `series=...` query value, so watchlist data is the source of truth. Cache key is `(symbol, series)`.

### `[dhan]` endpoints

```ini
profile_url = https://api.dhan.co/v2/profile
orders_url = https://api.dhan.co/v2/orders
```

Sandbox equivalents (commented in config) use base `https://sandbox.dhan.co/v2` with a separate sandbox token.

### Watchlist schema — `watchlist.csv`

```csv
symbol,security_id,series,target_price,dip_pct,portfolio_pct
RELIANCE,2885,EQ,1400.00,-0.40,5
TCS,11536,EQ,3900.00,-0.40,5
```

- `symbol` uppercased, unique
- `security_id` Dhan instrument ID (string)
- `series` NSE series per symbol (`EQ`, `RR`, ...), uppercased; defaults to `EQ` if the column/blank value is omitted
- `target_price` positive ceiling, never pay more
- `dip_pct` zero or negative per-row threshold
- `portfolio_pct` optional, default `0.0`, currently informational
- Target price is manually refreshed by the human; stale target = stale buy level

### Ladder schema — `ladder.csv`

```csv
from_pct,to_pct,qty
-0.40,-0.60,1
-0.60,-0.80,2
-0.80,-1.00,3
-1.00,-999,4
```

`Ladder.qty_for(pchange)` chooses the deepest reached threshold where `pchange <= from_pct`. Boundaries go to the deeper row: `-0.60 → 2`, `-0.80 → 3`, `-1.00 → 4`. No match falls back to `1`. Beta mode (`use_ladder=false`) ignores the file entirely.

---

## 7. Credentials and environment

Canonical names, set in hosting Env Variables panel or `.env`:

```env
CLIENT_CODE="your_dhan_client_id"
TOKEN="your_dhan_access_token"
```

- Values may arrive wrapped in double quotes; `main._clean_env_value` / `_env_lookup` and `dhan_broker._unwrap_quoted` strip them.
- `.env` is read first; process environment is the fallback (important for Env Variables panels).
- Backward-compatible aliases: `DHAN_CLIENT_ID`, `DHAN_ACCESS_TOKEN`.
- Token is valid 24 hours; must be replaced daily.
- Token is verified by `broker.verify()` on startup and once per hour. On failure, log `TOKEN_INVALID` and stop with no orders.
- Never add logging of raw credentials. `main.TokenMaskFilter` redacts token values and `access-token` patterns from log messages.

---

## 8. NSE feed requirements — `adapters/nse_feed.py`

All NSE-specific behavior is isolated here.

Live response shape for getSymbolData:

```json
{
  "equityResponse": [
    {
      "orderBook": {"lastPrice": 426.01},
      "metaData": {
        "pChange": -0.16,
        "previousClose": 426.69,
        "change": -0.68,
        "closePrice": 426.04
      },
      "tradeInfo": {"lastPrice": 426.01},
      "priceInfo": {"yearHigh": 462, "yearLow": 407}
    }
  ]
}
```

Parser priority:

- LTP: `orderBook.lastPrice` → `tradeInfo.lastPrice` → other legacy `lastPrice` keys
- `pChange`: `metaData.pChange`; if absent, derive from LTP and `previousClose` (fallbacks `prevClose`, `basePrice`, `closePrice`, `close`)
- Older quote-equity shape (`priceInfo.lastPrice`, `priceInfo.pChange`) remains supported as fallback
- `ts` is current time formatted IST `HH:MM:SS`

Hard requirements:

- Warm up `base_url` into `http.cookiejar.CookieJar` and reuse the opener/cookies
- Re-warm on HTTP `401`/`403` (clear cookies, warm again, retry request)
- Retries: default 3 retries with `1s`, `3s`, `9s` backoff (attempts = initial + retries)
- Timeout: default/configured `http_timeout=8`; always passed to `opener.open`, never `None`
- On HTTP `429`: double `poll_multiplier` (runner multiplies `poll_seconds` by it) and treat as retryable/FeedError after retries
- Per-symbol snapshot cache for 30 seconds (`_last_quotes`) so faster callers do not violate max 1 request/symbol/30s
- After retries exhausted, raise `FeedError`; caller skips only that symbol and keeps polling
- Never leak raw JSON to runner; return `Quote`

Headers include browser User-Agent, Accept, Accept-Language, Referer. No `Accept-Encoding` is set, so response is plain JSON via urllib.

---

## 9. Dhan broker requirements — `adapters/dhan_broker.py`

Constructor:

```python
DhanBroker(token, security_ids, client_id="", *, profile_url=..., orders_url=..., http_timeout=8.0, opener=None)
```

Behavior:

- `verify()` — `GET profile_url` with `access-token` header. Returns `True` only for 2xx; returns `False` for missing token, HTTP errors, network errors. Never logs header/token.
- `preview_order(symbol, qty, price)` — returns exact order JSON body, validates client ID, security ID, qty >= 1, positive finite price rounded to 2 dp. Used for dry-run logging and by `buy()`.
- `buy(symbol, qty, price)` — single `POST orders_url`, **no retry** (retrying could duplicate orders). Returns `orderId` as string. On HTTP rejection parses Dhan `errorCode`/`errorMessage` (e.g. `DH-911`) into `BrokerError`. Sets `self.last_order_status` from response `orderStatus`/`status`, fallback `SUBMITTED`/`REJECTED`/`FAILED`.
- `dhanClientId` is required in the order payload and must be `CLIENT_CODE`.
- Token is private, masked in `__repr__`, and sanitized from exception text.

Exact order payload shape:

```json
{
  "dhanClientId": "<CLIENT_CODE>",
  "securityId": "<security_id>",
  "exchangeSegment": "NSE",
  "transactionType": "BUY",
  "quantity": 1,
  "orderType": "LIMIT",
  "productType": "CNC",
  "price": 1380.0,
  "validity": "DAY",
  "disclosedQuantity": 0
}
```

Note: `exchangeSegment` is intentionally `NSE` per the project requirement. Do not "improve" order fields without explicit user instruction.

---

## 10. Strategy semantics — `strategy.py`

Pure decision logic (no file/network/time I/O). `run_once(feed, broker, watchlist, ...)` uses injected `Feed`/`Broker` doubles so tests need zero I/O.

Data types:

- `WatchItem(symbol, security_id, target_price, dip_pct, portfolio_pct=0.0, series="EQ")`
- `LadderRow(from_pct, to_pct, qty)` / `Ladder(rows)`
- `SymbolDecision(symbol, quote, target_price, dip_pct, decision, reason, qty, selected)`
- `StrategyResult(decisions, candidate)`
- `OrderIntent(symbol, qty, price)`
- `OrderExecution(intent, order_id, dry_run)`
- `CycleResult(result, execution)`

Eligibility (both inclusive):

```python
quote.pchange <= item.dip_pct and quote.ltp <= item.target_price
```

Picker among eligible, not already bought:

1. deepest `pchange` (most negative)
2. lower `ltp / target_price`
3. earlier watchlist row

After pick:

- Beta qty = `1`; v0.2 qty = `ladder.qty_for(pchange)`
- `qty < min_qty` → blocked reason `below_min_qty`
- `max_value_per_order` exceeded → blocked reason `max_value_per_order_exceeded`
- `orders_today >= max_orders_per_day` → all otherwise-eligible rows get `max_orders_per_day_reached`
- already-bought symbol → SKIP `already_bought_today`
- non-selected eligible rows → SKIP `not_deepest`
- winner → decision `BUY`, reason `dip_and_price_met`
- Order limit price = `round(ltp, 2)`; strategy does not round for eligibility
- `dry_run=True` means `execute_candidate`/`run_once` never calls `broker.buy`

Key reason strings are logged but tests mainly assert order behavior.

---

## 11. Runner behavior — `runner.py`

`Runner` is wired with `Config`, `Feed`, `Broker`, watchlist, optional ladder, trades path, logger, and injectable `now`/`sleep`/`monotonic`.

### Clock window

`is_market_open(now, market_open, market_close, holidays)`:

- Converts naive/aware datetimes to `Asia/Kolkata`
- Rejects Saturday/Sunday
- Rejects configured `YYYY-MM-DD` holidays
- Accepts included endpoints `09:15 <= time <= 15:30`
- 09:00–09:15 pre-open is outside and ignored
- Outside window: log `MARKET_CLOSED` once per day, sleep, no feed calls/orders

### Poll cycle (`poll_once`)

1. Load/retain today's trade state from `log/trades.jsonl`
2. For each watchlist item call `feed.quotes([symbol])` individually
   - Any exception → log `ERROR` line with `decision=SKIP reason=feed_error`, continue
   - Empty result → log warning `reason=no_quote`
3. Evaluate quotes with strategy and current guards
4. Log one decision line per symbol for that poll
5. If candidate exists, submit via `_submit_candidate`

Decision line format:

```text
ts=HH:MM:SS symbol=... ltp=... pChange=... target=... dip=... decision=... reason=...
```

### Order execution and logging

- Dry run: log `ORDER_DRY_RUN ts=... request=<JSON> orderId=null status=DRY_RUN`, never call `broker.buy`, never write `trades.jsonl`
- Live:
  - If `static_ip_whitelisted=false`: log `ORDER_BLOCKED ... status=REJECTED reason=static_ip_not_whitelisted`, no send
  - Log `ORDER_ATTEMPT ... request=<JSON>`
  - Call `broker.buy(symbol, qty, round(ltp, 2))`
  - Success: log `ORDER_PLACED ... request=<JSON> orderId=... status=<broker status>`, update in-memory daily state immediately, append `trades.jsonl`
  - Failure: log `ORDER_FAILED ... request=<JSON> orderId=null status=<status> error=...`, do not mark bought
- Request JSON comes from `broker.preview_order` when available; otherwise runner falls back to a generic `{symbol, qty, price}` dict (do not add Dhan-specific fields in runner)

### Token verification

- On startup: failure logs `TOKEN_INVALID — stopping; no orders will be placed`, returns exit code 1
- Hourly inside loop based on monotonic clock: same failure behavior
- Verification exception logs `TOKEN_VERIFY_ERROR` then `TOKEN_INVALID`

### Trade state — `log/trades.jsonl`

Each live placed order appends one JSON line:

```json
{"date":"2026-12-29","order_id":"...","price":1380.0,"qty":1,"status":"SUBMITTED","symbol":"RELIANCE","ts":"10:00:00"}
```

`load_trades_state(path, "YYYY-MM-DD")` returns `(bought_symbols, order_count)` and ignores lines for other dates, malformed lines, and statuses `REJECTED`/`FAILED`/`DRY_RUN`. In-memory state is updated before disk append; append failure logs `TRADE_LOG_FAILED`.

---

## 12. Entrypoint — `main.py`

- `load_config(path)` → `Config`; supports keys in `[bot]`, `[nse]`, `[dhan]`, or defaults fallback
- `load_paths(path)` → resolves watchlist/ladder/trades/log/env relative to config directory
- `load_watchlist(path)` validates required columns, unique symbols, Dhan security IDs, positive target, non-positive dip
- `load_ladder(path)` validates rows/qty
- `load_env_file(path)` parses `.env`, strips `export` prefix, comments, quotes
- `load_dhan_credentials(path)` → `(client_code, token)` from `.env` then process env; `CLIENT_CODE`/`TOKEN` preferred, legacy names fallback
- `setup_logging(log_file, level, token)` configures file + stderr handlers and `TokenMaskFilter`
- CLI:
  - `python3 main.py` uses config `dry_run`
  - `python3 main.py --dry-run` forces dry run
  - `python3 main.py --live` forces live
  - `--config path/to/config.ini` optional
- Exit codes: `0` normal/Ctrl-C, `1` token invalid, `2` config/data load error

Startup log includes `dry_run`, symbol count, window, guards, whether client code is SET/MISSING, and masked token placeholder only.

---

## 13. Tests and verification

Run:

```bash
python3 -m unittest discover tests
```

Current tests cover:

- Four trigger outcomes via `subTest`: no dip; dip above ceiling; one eligible; multiple eligible → deepest only
- Inclusive boundaries: exactly `-0.40` triggers, exactly `target_price` triggers, `-0.39` does not
- Tie-breaks: lower `ltp/target`, then watchlist order
- Global daily cap and already-bought symbol skip
- Value guard and dry-run no-call behavior
- Ladder v0.2 boundaries and beta ignoring ladder
- Market window boundaries, weekends, holidays
- Runner dry-run logs candidate/order and sends nothing
- Runner live placement persists `trades.jsonl`; fresh Runner/restart does not place a second order
- Network `FeedError` logs `ERROR` and poll continues with next symbol
- Dhan payload includes `dhanClientId`, secret masking, quoted env credentials
- NSE NextApi payload parsing and exact constructed URL

Tests must remain offline, token-free, money-free, fast (<1s). Do not add sleeps/network calls to tests; inject `sleep`, `now`, `monotonic`, opener/doubles.

Manual smoke check used:

```bash
python3 main.py --dry-run
```

With no token it should log `TOKEN_INVALID` and exit 1 without orders.

---

## 14. Common pitfalls / do not do

- Do not let `runner.py` read raw NSE/Dhan payload keys.
- Do not call Dhan `/v2/marketfeed/quote` or add paid data dependencies.
- Do not retry `DhanBroker.buy()` automatically — duplicate order risk.
- Do not place orders outside 09:15–15:30 IST, on weekends, or on configured holidays.
- Do not treat dry run as a trade for daily state; dry runs must not block a later live order.
- Do not write live orders without persisting/appending to `log/trades.jsonl`.
- Do not forget `dhanClientId` in order payload or `CLIENT_CODE` wiring.
- Do not log the token, include it in exception text, or print `.env` contents.
- Do not remove the 8s timeout, 1/3/9s backoff, 30s per-symbol cache, or 429 poll-interval doubling.
- Do not change `exchangeSegment=NSE`, `productType=CNC`, `orderType=LIMIT`, `validity=DAY` without explicit instruction.
- Do not hardcode a fixed series such as `RR`; series is per-symbol data in `watchlist.csv` and is wired into `NseFeed(series_by_symbol=...)`.
- Do not add pip requirements or non-stdlib imports.
- Do not commit `.env`, tokens, `log/`, or `__pycache__`.

---

## 15. Extending safely

### Add another price source (e.g. paid Dhan feed)

1. Create `adapters/dhan_feed.py` implementing `Feed` and returning `ports.Quote`.
2. Add URL setting to `config.ini`.
3. Wire it in `main.py` based on config.
4. Leave `ports.py`, `strategy.py`, `runner.py` untouched.

### Change entry/exit rules

- Edit eligibility/picker/sizing only in `strategy.py` (and `ladder.csv` for qty).
- Keep both conditions inclusive unless requirement changes.
- Add offline tests in `tests/test_trigger.py` using `FakeFeed`/`RecordingBroker`.

### Change NSE endpoint/parser

- Edit `config.ini` `[nse]` values and `adapters/nse_feed.py` `_parse_quote`/`_quote_sources`.
- Keep cookie, retry, timeout, cache, and 429 behavior.
- Add a fixture test for the new response shape.

### Change Dhan order API

- Edit only `adapters/dhan_broker.py` (`preview_order`, headers, error parsing) and config endpoint if needed.
- Preserve token redaction and no-retry order semantics.

---

## 16. Acceptance checklist

- `python3 -m unittest discover tests` passes
- Dry-run inside market hours logs one line per symbol per poll and `ORDER_DRY_RUN`, sends nothing, creates no trade record
- Live run on whitelisted static IP with `dry_run=false` sends at most one CNC order per day; `trades.jsonl` blocks duplicates after restart
- Killing network mid-run logs `ERROR` per failed symbol and the loop keeps polling
- Token invalid/missing logs `TOKEN_INVALID` and stops before any order
- No token appears in `log/bot.log`, stdout, or stderr
