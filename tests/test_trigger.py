from __future__ import annotations

import json
import logging
import tempfile
import unittest
from datetime import datetime, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

from adapters.dhan_broker import DhanBroker
from adapters.nse_feed import NseFeed
from ports import Quote
from runner import Config, Runner, is_market_open, load_trades_state
from strategy import (
    Ladder,
    LadderRow,
    WatchItem,
    evaluate_quotes,
    run_once,
)
from tests.fake_feed import FakeFeed, RecordingBroker

IST = ZoneInfo("Asia/Kolkata")


def watchlist() -> list[WatchItem]:
    return [
        WatchItem("RELIANCE", "2885", 1400.00, -0.40, 5.0),
        WatchItem("TCS", "11536", 3900.00, -0.40, 5.0),
    ]


def quote(symbol: str, ltp: float, pchange: float, ts: str = "10:00:00") -> Quote:
    return Quote(symbol=symbol, ltp=ltp, pchange=pchange, ts=ts)


class TriggerTests(unittest.TestCase):
    def test_four_outcomes(self) -> None:
        cases = [
            {
                "name": "no dip",
                "quotes": {"RELIANCE": quote("RELIANCE", 1380.0, -0.10)},
                "expect": [],
            },
            {
                "name": "dip but price above ceiling",
                "quotes": {"RELIANCE": quote("RELIANCE", 1410.0, -0.50)},
                "expect": [],
            },
            {
                "name": "dip, price ok, one eligible",
                "quotes": {"RELIANCE": quote("RELIANCE", 1380.0, -0.50)},
                "expect": [("RELIANCE", 1, 1380.0)],
            },
            {
                "name": "dip, several eligible -> deepest only",
                "quotes": {
                    "RELIANCE": quote("RELIANCE", 1380.0, -0.50),
                    "TCS": quote("TCS", 3800.0, -0.90),
                },
                "expect": [("TCS", 1, 3800.0)],
            },
        ]

        for case in cases:
            with self.subTest(case=case["name"]):
                broker = RecordingBroker()
                cycle = run_once(
                    FakeFeed(case["quotes"]),
                    broker,
                    watchlist(),
                    max_value_per_order=25000,
                )
                self.assertEqual(broker.orders, case["expect"])
                if case["expect"]:
                    self.assertIsNotNone(cycle.execution)
                    self.assertIsNotNone(cycle.result.candidate)
                    self.assertEqual(
                        cycle.result.candidate.symbol, case["expect"][0][0]
                    )
                else:
                    self.assertIsNone(cycle.result.candidate)
                    self.assertIsNone(cycle.execution)

    def test_inclusive_boundaries(self) -> None:
        cases = [
            {
                "name": "exactly -0.40 triggers",
                "quote": quote("RELIANCE", 1399.0, -0.40),
                "expect_order": True,
            },
            {
                "name": "exactly target_price triggers",
                "quote": quote("RELIANCE", 1400.0, -0.50),
                "expect_order": True,
            },
            {
                "name": "-0.39 does not trigger",
                "quote": quote("RELIANCE", 1399.0, -0.39),
                "expect_order": False,
            },
        ]
        for case in cases:
            with self.subTest(case=case["name"]):
                broker = RecordingBroker()
                run_once(
                    FakeFeed({"RELIANCE": case["quote"]}),
                    broker,
                    watchlist()[:1],
                )
                self.assertEqual(bool(broker.orders), case["expect_order"])

    def test_picker_tie_breaks(self) -> None:
        # Equal pChange: lower ltp/target_price wins.
        broker = RecordingBroker()
        run_once(
            FakeFeed(
                {
                    "RELIANCE": quote("RELIANCE", 1350.0, -0.50),  # 0.964
                    "TCS": quote("TCS", 3800.0, -0.50),            # 0.974
                }
            ),
            broker,
            watchlist(),
        )
        self.assertEqual(broker.orders, [("RELIANCE", 1, 1350.0)])

        # Equal pChange and equal ratio: earlier watchlist row wins.
        broker = RecordingBroker()
        items = [
            WatchItem("RELIANCE", "2885", 100.0, -0.40),
            WatchItem("TCS", "11536", 100.0, -0.40),
        ]
        run_once(
            FakeFeed(
                {
                    "RELIANCE": quote("RELIANCE", 90.0, -0.50),
                    "TCS": quote("TCS", 90.0, -0.50),
                }
            ),
            broker,
            items,
        )
        self.assertEqual(broker.orders, [("RELIANCE", 1, 90.0)])

    def test_one_order_per_day_and_symbol(self) -> None:
        broker = RecordingBroker()
        cycle = run_once(
            FakeFeed({"RELIANCE": quote("RELIANCE", 1380.0, -0.50)}),
            broker,
            watchlist()[:1],
            orders_today=1,
            max_orders_per_day=1,
        )
        self.assertEqual(broker.orders, [])
        self.assertIsNone(cycle.result.candidate)

        broker = RecordingBroker()
        run_once(
            FakeFeed({"RELIANCE": quote("RELIANCE", 1380.0, -0.50)}),
            broker,
            watchlist()[:1],
            bought_symbols={"RELIANCE"},
            max_orders_per_day=5,
        )
        self.assertEqual(broker.orders, [])

    def test_value_guard_and_dry_run(self) -> None:
        broker = RecordingBroker()
        run_once(
            FakeFeed({"RELIANCE": quote("RELIANCE", 1380.0, -0.50)}),
            broker,
            watchlist()[:1],
            max_value_per_order=1000,
        )
        self.assertEqual(broker.orders, [])

        broker = RecordingBroker()
        cycle = run_once(
            FakeFeed({"RELIANCE": quote("RELIANCE", 1380.0, -0.50)}),
            broker,
            watchlist()[:1],
            dry_run=True,
        )
        self.assertEqual(broker.orders, [])
        self.assertIsNotNone(cycle.execution)
        self.assertTrue(cycle.execution.dry_run)
        self.assertIsNone(cycle.execution.order_id)

    def test_ladder_v02(self) -> None:
        ladder = Ladder(
            [
                LadderRow(-0.40, -0.60, 1),
                LadderRow(-0.60, -0.80, 2),
                LadderRow(-0.80, -1.00, 3),
                LadderRow(-1.00, -999, 4),
            ]
        )
        expected = [
            (-0.40, 1),
            (-0.50, 1),
            (-0.60, 2),
            (-0.70, 2),
            (-0.80, 3),
            (-1.00, 4),
            (-1.50, 4),
        ]
        for pchange, qty in expected:
            with self.subTest(pchange=pchange):
                self.assertEqual(ladder.qty_for(pchange), qty)

        broker = RecordingBroker()
        run_once(
            FakeFeed({"TCS": quote("TCS", 3800.0, -0.90)}),
            broker,
            watchlist()[1:],
            use_ladder=True,
            ladder=ladder,
            max_value_per_order=100000,
        )
        self.assertEqual(broker.orders, [("TCS", 3, 3800.0)])

        # Beta ignores the ladder entirely.
        broker = RecordingBroker()
        run_once(
            FakeFeed({"TCS": quote("TCS", 3800.0, -0.90)}),
            broker,
            watchlist()[1:],
            use_ladder=False,
            ladder=ladder,
            max_value_per_order=100000,
        )
        self.assertEqual(broker.orders, [("TCS", 1, 3800.0)])


class RunnerTests(unittest.TestCase):
    def test_market_window(self) -> None:
        holiday = "2026-12-29"
        cases = [
            (datetime(2026, 12, 29, 9, 14, 59, tzinfo=IST), False, ()),
            (datetime(2026, 12, 29, 9, 15, 0, tzinfo=IST), True, ()),
            (datetime(2026, 12, 29, 15, 30, 0, tzinfo=IST), True, ()),
            (datetime(2026, 12, 29, 15, 30, 1, tzinfo=IST), False, ()),
            (datetime(2026, 12, 27, 10, 0, 0, tzinfo=IST), False, ()),  # Sunday
            (datetime(2026, 12, 29, 10, 0, 0, tzinfo=IST), False, (holiday,)),
        ]
        for moment, expected, holidays in cases:
            with self.subTest(moment=moment):
                self.assertEqual(
                    is_market_open(moment, "09:15", "15:30", holidays),
                    expected,
                )

    def test_dry_run_poll_logs_candidate_and_sends_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trades = Path(tmp) / "trades.jsonl"
            logger = logging.getLogger("test.runner.dry_run")
            logger.handlers.clear()
            logger.propagate = False
            logger.setLevel(logging.INFO)
            records: list[str] = []

            class ListHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    records.append(record.getMessage())

            logger.addHandler(ListHandler())
            broker = RecordingBroker()
            runner = Runner(
                config=Config(
                    dry_run=True,
                    max_value_per_order=25000,
                    poll_seconds=30,
                ),
                feed=FakeFeed({"RELIANCE": quote("RELIANCE", 1380.0, -0.50)}),
                broker=broker,
                watchlist=watchlist()[:1],
                trades_path=trades,
                logger=logger,
            )
            outcome = runner.poll_once(
                now=datetime(2026, 12, 29, 10, 0, 0, tzinfo=IST)
            )
            self.assertIsNotNone(outcome.order)
            self.assertTrue(outcome.order.dry_run)
            self.assertEqual(broker.orders, [])
            self.assertFalse(trades.exists())
            joined = "\n".join(records)
            self.assertIn("decision=BUY", joined)
            self.assertIn("ORDER_DRY_RUN", joined)
            self.assertIn("request=", joined)

    def test_live_once_persists_trade_and_blocks_second_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trades = Path(tmp) / "trades.jsonl"
            logger = logging.getLogger("test.runner.live")
            logger.handlers.clear()
            logger.propagate = False
            logger.addHandler(logging.NullHandler())
            broker = RecordingBroker()
            runner = Runner(
                config=Config(
                    dry_run=False,
                    static_ip_whitelisted=True,
                    max_orders_per_day=1,
                    max_value_per_order=25000,
                ),
                feed=FakeFeed(
                    {
                        "RELIANCE": quote("RELIANCE", 1380.0, -0.50),
                        "TCS": quote("TCS", 3800.0, -0.90),
                    }
                ),
                broker=broker,
                watchlist=watchlist(),
                trades_path=trades,
                logger=logger,
            )
            moment = datetime(2026, 12, 29, 10, 0, 0, tzinfo=IST)
            first = runner.poll_once(now=moment)
            self.assertEqual(broker.orders, [("TCS", 1, 3800.0)])
            self.assertEqual(first.order.order_id, "FAKE-1")
            self.assertTrue(trades.exists())

            # A fresh Runner simulates a restart: trades.jsonl prevents a 2nd order.
            restarted_broker = RecordingBroker()
            restarted = Runner(
                config=Config(dry_run=False, max_orders_per_day=1),
                feed=FakeFeed(
                    {
                        "RELIANCE": quote("RELIANCE", 1380.0, -0.50),
                        "TCS": quote("TCS", 3800.0, -0.90),
                    }
                ),
                broker=restarted_broker,
                watchlist=watchlist(),
                trades_path=trades,
                logger=logger,
            )
            second = restarted.poll_once(now=moment)
            self.assertEqual(restarted_broker.orders, [])
            self.assertIsNone(second.order)
            bought, count = load_trades_state(trades, "2026-12-29")
            self.assertEqual(bought, {"TCS"})
            self.assertEqual(count, 1)
            entry = json.loads(trades.read_text(encoding="utf-8").strip())
            self.assertEqual(entry["order_id"], "FAKE-1")
            self.assertEqual(entry["qty"], 1)

    def test_network_failure_logs_error_and_continues(self) -> None:
        class FailingFeed:
            def __init__(self) -> None:
                self.calls = 0

            def quotes(self, symbols: list[str]) -> list[Quote]:
                self.calls += 1
                if symbols[0] == "RELIANCE":
                    from ports import FeedError

                    raise FeedError("network down")
                return [quote("TCS", 3800.0, -0.90)]

        with tempfile.TemporaryDirectory() as tmp:
            logger = logging.getLogger("test.runner.network")
            logger.handlers.clear()
            logger.propagate = False
            logger.setLevel(logging.INFO)
            records: list[tuple[int, str]] = []

            class ListHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    records.append((record.levelno, record.getMessage()))

            logger.addHandler(ListHandler())
            feed = FailingFeed()
            broker = RecordingBroker()
            runner = Runner(
                config=Config(
                    dry_run=False,
                    max_orders_per_day=1,
                    max_value_per_order=25000,
                ),
                feed=feed,
                broker=broker,
                watchlist=watchlist(),
                trades_path=Path(tmp) / "trades.jsonl",
                logger=logger,
            )
            outcome = runner.poll_once(
                now=datetime(2026, 12, 29, 10, 0, 0, tzinfo=IST)
            )
            self.assertEqual(feed.calls, 2)
            self.assertEqual(broker.orders, [("TCS", 1, 3800.0)])
            self.assertTrue(
                any(
                    level >= logging.ERROR and "reason=feed_error" in message
                    for level, message in records
                )
            )
            self.assertIsNotNone(outcome.order)


class AdapterTests(unittest.TestCase):
    def test_dhan_order_payload_and_secret_masking(self) -> None:
        broker = DhanBroker(
            "super-secret-token",
            {"RELIANCE": "2885"},
            client_id="1000000001",
        )
        payload = broker.preview_order("RELIANCE", 1, 1380.126)
        self.assertEqual(
            payload,
            {
                "dhanClientId": "1000000001",
                "securityId": "2885",
                "exchangeSegment": "NSE",
                "transactionType": "BUY",
                "quantity": 1,
                "orderType": "LIMIT",
                "productType": "CNC",
                "price": 1380.13,
                "validity": "DAY",
                "disclosedQuantity": 0,
            },
        )
        self.assertNotIn("super-secret-token", repr(broker))

        from main import TokenMaskFilter

        record = logging.LogRecord(
            "x",
            logging.INFO,
            __file__,
            1,
            "token=super-secret-token access-token: super-secret-token",
            (),
            None,
        )
        TokenMaskFilter("super-secret-token").filter(record)
        self.assertNotIn("super-secret-token", record.getMessage())

    def test_nse_nextapi_quote_parsing_and_url(self) -> None:
        payload = {
            "equityResponse": [
                {
                    "orderBook": {"lastPrice": 426.01},
                    "metaData": {
                        "symbol": "EMBASSY",
                        "series": "RR",
                        "previousClose": 426.69,
                        "change": -0.68,
                        "pChange": -0.16,
                        "closePrice": 426.04,
                    },
                    "tradeInfo": {"lastPrice": 426.01},
                    "priceInfo": {"yearHigh": 462, "yearLow": 407},
                }
            ]
        }

        class Response:
            status = 200

            def read(self) -> bytes:
                return json.dumps(payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

        class Opener:
            def __init__(self) -> None:
                self.calls: list[tuple[str, float]] = []

            def open(self, request, timeout=None):
                self.calls.append((request.full_url, timeout))
                return Response()

        opener = Opener()
        feed = NseFeed(
            series_by_symbol={"EMBASSY": "RR"},
            now=lambda: datetime(2026, 12, 29, 10, 0, 0, tzinfo=IST),
            sleep=lambda _: None,
            monotonic=lambda: 0.0,
        )
        feed._opener = opener
        quote_obj = feed.quotes(["EMBASSY"])[0]

        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(opener.calls[0][0], "https://www.nseindia.in")
        self.assertEqual(
            opener.calls[1][0],
            "https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
            "?functionName=getSymbolData&marketType=N&series=RR&symbol=EMBASSY",
        )
        self.assertEqual(opener.calls[1][1], 8.0)
        self.assertEqual(quote_obj.symbol, "EMBASSY")
        self.assertEqual(quote_obj.ltp, 426.01)
        self.assertEqual(quote_obj.pchange, -0.16)
        self.assertEqual(quote_obj.ts, "10:00:00")

        # If pChange is absent, derive it from ltp and previousClose.
        payload["equityResponse"][0]["metaData"].pop("pChange")
        derived = feed._parse_quote("EMBASSY", payload)
        self.assertAlmostEqual(derived.pchange, (426.01 - 426.69) / 426.69 * 100.0)

    def test_watchlist_series_is_per_symbol(self) -> None:
        from main import load_watchlist

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watchlist.csv"
            path.write_text(
                "symbol,security_id,series,target_price,dip_pct,portfolio_pct\n"
                "RELIANCE,2885,EQ,1400.00,-0.40,5\n"
                "EMBASSY,12345,RR,430.00,-0.40,5\n",
                encoding="utf-8",
            )
            items = load_watchlist(path)
            self.assertEqual(
                [(item.symbol, item.series) for item in items],
                [("RELIANCE", "EQ"), ("EMBASSY", "RR")],
            )

            class EmptyResponse:
                status = 200

                def read(self) -> bytes:
                    return b'{"equityResponse":[]}'

                def __enter__(self):
                    return self

                def __exit__(self, *args) -> None:
                    return None

            class Opener:
                def __init__(self) -> None:
                    self.urls: list[str] = []

                def open(self, request, timeout=None):
                    self.urls.append(request.full_url)
                    return EmptyResponse()

            opener = Opener()
            feed = NseFeed(
                series_by_symbol={item.symbol: item.series for item in items},
                sleep=lambda _: None,
                monotonic=lambda: 0.0,
            )
            feed._opener = opener
            with self.assertRaises(Exception):
                feed.quotes(["EMBASSY"])
            quote_url = opener.urls[-1]
            self.assertIn("series=RR&symbol=EMBASSY", quote_url)

    def test_dhan_env_credentials_are_unquoted(self) -> None:
        import os
        from unittest.mock import patch

        from main import load_dhan_credentials

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                'CLIENT_CODE="1000000001"\nTOKEN="quoted-token"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                load_dhan_credentials(env_path),
                ("1000000001", "quoted-token"),
            )
            with patch.dict(
                os.environ,
                {
                    "CLIENT_CODE": '"2000000002"',
                    "TOKEN": '"panel-token"',
                },
            ):
                self.assertEqual(
                    load_dhan_credentials(Path(tmp) / "missing.env"),
                    ("2000000002", "panel-token"),
                )


if __name__ == "__main__":
    unittest.main()
