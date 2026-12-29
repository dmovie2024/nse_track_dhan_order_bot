# NSE Dip-Buy Bot → DhanHQ v2

A small, dependency-free Python bot that watches an NSE watchlist, detects a dip using the unofficial NSE `NextApi` quote snapshot, and places at most one CNC LIMIT BUY order through the DhanHQ v2 Trading API.

- **Python 3.11+ standard library only** — no `pip install`, no packages
- **Equity CNC**, LIMIT at LTP, DAY validity
- **Beta v0.1:** qty `1`, one order per day, an order or none
- **v0.2 (optional):** qty from `ladder.csv` when `use_ladder=true`
- **Dry-run by default:** logs the order it would send, sends nothing
- **NSE cash window:** 09:15–15:30 IST, Mon–Fri, excluding configured holidays
- **Running cost:** ₹0/month — no Dhan Data API subscription

> The NSE quote endpoint is unofficial and undocumented. It can change, throttle, or block without notice. All NSE-specific parsing lives in `adapters/nse_feed.py`.

---

## Quick start

### 1. Set Dhan credentials

Set these in your hosting Env Variables panel, or in `.env`:

```env
CLIENT_CODE="your_dhan_client_id"
TOKEN="your_dhan_access_token"
```

Keep the values wrapped in double quotes if your environment panel expects them; the loader strips surrounding quotes. `TOKEN` is valid for 24 hours, so refresh it daily. `DHAN_ACCESS_TOKEN` is still supported as a fallback name.

**Never commit `.env`.** `.env.example` is the safe template.

### 2. Edit the watchlist

`watchlist.csv`:

```csv
symbol,security_id,series,target_price,dip_pct,portfolio_pct
RELIANCE,2885,EQ,1400.00,-0.40,5
TCS,11536,EQ,3900.00,-0.40,5
```

- `security_id` — Dhan instrument ID from the [Dhan instrument master](https://images.dhan.co/api-data/api-scrip-master.csv)
- `series` — NSE series for that symbol (`EQ` for ordinary equity, `RR` for REITs such as `EMBASSY`, etc.); used in the NSE quote URL per row
- `target_price` — your hard ceiling; the bot never pays more
- `dip_pct` — per-symbol dip threshold (e.g. `-0.40` means -0.40% or deeper)
- `portfolio_pct` — informational allocation field; beta sizing does not use it

Refresh `target_price` after every fill. A stale ceiling can make the bot buy at an old level.

### 3. Check `config.ini`

Defaults are safe:

```ini
[bot]
poll_seconds = 30
market_open = 09:15
market_close = 15:30
dry_run = true
max_orders_per_day = 1
min_qty = 1
max_value_per_order = 25000
capital_inr =
static_ip_whitelisted = true
http_timeout = 8
http_retries = 3
log_level = INFO
use_ladder = false
holidays =
```

Run a dry run first:

```bash
python3 main.py --dry-run
```

When you are ready for live orders on a whitelisted static IP:

```bash
python3 main.py --live
```

`--live` overrides `dry_run=true` from `config.ini`. You can also set `dry_run = false` in `config.ini`.

### 4. Run tests

```bash
python3 -m unittest discover tests
```

Tests are fully offline: no network, no token, no orders.

---

## What the bot does

Each poll cycle:

1. Fetches each watchlist symbol from the NSE snapshot endpoint.
2. A symbol is **eligible** when both conditions are true (inclusive):
   - `pChange <= dip_pct`
   - `ltp <= target_price`
3. Among eligible symbols, picks **one**:
   - deepest `pChange` (most negative)
   - tie → lower `ltp / target_price`
   - tie → earlier row in `watchlist.csv`
4. Applies safety guards:
   - `orders_today < max_orders_per_day`
   - symbol not already bought today
   - `qty >= min_qty`
   - `qty * price <= max_value_per_order`
5. Places a LIMIT BUY at LTP rounded to 2 decimal places, or logs the dry-run request.
6. Records a live order in `log/trades.jsonl` so a restart cannot buy again that day.

### v0.2 ladder

The beta ignores `ladder.csv`. To enable ladder sizing, set:

```ini
use_ladder = true
```

`ladder.csv`:

```csv
from_pct,to_pct,qty
-0.40,-0.60,1
-0.60,-0.80,2
-0.80,-1.00,3
-1.00,-999,4
```

Boundaries belong to the deeper row: exactly `-0.60` uses qty `2`, exactly `-1.00` uses qty `4`.

---

## NSE quote endpoint

The feed uses the live NextApi URL:

```text
https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData&marketType=N&series={series}&symbol={symbol}
```

`{series}` and `{symbol}` are filled from each `watchlist.csv` row, so one watchlist can mix `EQ` and `RR` symbols.

Response parsing in `adapters/nse_feed.py` reads:

- LTP: `equityResponse[0].orderBook.lastPrice` (fallback `tradeInfo.lastPrice`)
- `pChange`: `equityResponse[0].metaData.pChange`
- Previous close fallback: `metaData.previousClose`

Feed behavior:

- Reuses an `http.cookiejar.CookieJar` after warming up `https://www.nseindia.in`
- Re-warms on HTTP `401` / `403`
- 3 retries with `1s / 3s / 9s` backoff
- `http_timeout = 8` seconds, never unset
- Doubles the poll interval on HTTP `429`
- Caches each symbol snapshot for 30 seconds
- Raises `FeedError` after retries; the runner skips only that symbol and keeps polling

> **Series note:** `series` is per-symbol data in `watchlist.csv`. Use `EQ` for ordinary equities like `RELIANCE`/`TCS`, and `RR` for REITs like `EMBASSY`. The old literal `series=RR` URL in `config.ini` is still tolerated, but the watchlist row's series takes precedence.

---

## DhanHQ v2 API usage

Only the free Trading API is used:

- `GET /v2/profile` — token verification
- `POST /v2/orders` — order placement

The paid Data/Market Quote API (`/v2/marketfeed/quote`, ₹499 + GST/month) is **not used**.

Order payload includes:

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

- Static IP whitelisting is required by Dhan for live orders. If the IP is not whitelisted, Dhan rejects with `DH-911`.
- `static_ip_whitelisted=false` in `config.ini` blocks live order submission locally.
- The token is never logged and is masked by a logging filter. `dhanClientId` is sent in the order body as required.

---

## Files

```text
config.ini                  # poll, window, guards, endpoints, paths
watchlist.csv               # symbols, Dhan security IDs, NSE series, ceilings, dip thresholds
ladder.csv                  # v0.2 qty ladder (ignored in beta mode)
.env / .env.example         # CLIENT_CODE and TOKEN (never commit .env)
ports.py                    # Quote, Feed/Broker Protocols, errors — stable contract
adapters/nse_feed.py        # ONLY NSE URL/JSON/cookie/throttle code
adapters/dhan_broker.py     # ONLY Dhan URL/headers/order-field code
strategy.py                 # pure quotes → decision logic, no I/O
runner.py                   # IST window, poll loop, guards, logging, trade state
main.py                     # entrypoint, config/CSV/env loading, logging setup
tests/fake_feed.py          # FakeFeed + RecordingBroker
tests/test_trigger.py       # offline unit tests
log/bot.log                 # runtime log (generated)
log/trades.jsonl            # placed-order state for restart safety (generated)
```

---

## Logs and state

`log/bot.log` contains one decision line per poll per symbol:

```text
ts=10:00:00 symbol=RELIANCE ltp=1380.00 pChange=-0.50 target=1400.00 dip=-0.40 decision=BUY reason=dip_and_price_met qty=1
```

Order attempts include the request JSON and response `orderId` / status:

```text
ORDER_DRY_RUN ... request={...} orderId=null status=DRY_RUN
ORDER_ATTEMPT ... request={...}
ORDER_PLACED ... request={...} orderId=... status=...
ORDER_FAILED ... request={...} orderId=null status=REJECTED error=...
```

`log/trades.jsonl` is appended after a live order is placed. On restart or the next poll, it prevents a second order for that symbol/day and enforces `max_orders_per_day`.

If a poll fails with a network/feed error, the runner logs `ERROR` and continues polling.

---

## Running on a schedule

- **Dry-run from home:** launch at **09:10 IST** so the first poll lands inside the 09:15 window. Quotes and `/profile` work without IP whitelisting.
- **Live trading:** use a small Indian-region VPS with one dedicated static IP, whitelist it at `web.dhan.co`, and run under `systemd` with `Restart=on-failure`. Home IPs change and whitelisting is locked for 7 days.
- Do not use serverless/cloud functions: pooled egress IPs cannot be whitelisted and a 30-second poll loop is the wrong shape.
- GTT is not a substitute for this bot: GTT orders can remain armed for a year without re-validating your target.

Example cron entry (09:10 IST, Monday–Friday):

```cron
10 9 * * 1-5 cd /path/to/nse_dip_buy_dhan_bot && /usr/bin/python3 main.py >> log/cron.log 2>&1
```

Add exchange holidays to `holidays` in `config.ini` as comma-separated `YYYY-MM-DD` dates.

---

## Safety checklist before going live

- [ ] `python3 -m unittest discover tests` is green
- [ ] `dry_run=true` run inside market hours logs candidates and sends nothing
- [ ] `CLIENT_CODE` and `TOKEN` are current (token expires after 24h)
- [ ] `target_price` values are fresh
- [ ] `max_orders_per_day`, `min_qty`, and `max_value_per_order` are set as intended
- [ ] VPS static IP is whitelisted on Dhan
- [ ] No `.env`, token, or log file is committed to git
