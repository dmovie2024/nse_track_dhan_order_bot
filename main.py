"""Entrypoint: load config/data files, wire adapters, start the runner."""

from __future__ import annotations

import argparse
import configparser
import csv
import logging
import math
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Sequence

from adapters.dhan_broker import DhanBroker
from adapters.nse_feed import NseFeed
from runner import Config, Runner
from strategy import Ladder, LadderRow, WatchItem


@dataclass(frozen=True)
class DataPaths:
    watchlist: Path
    ladder: Path
    trades: Path
    log: Path
    env: Path


def _read_parser(path: str | Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"config file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as handle:
        parser.read_file(handle)
    return parser


def _cfg(parser: configparser.ConfigParser, key: str, default: Any = None) -> Any:
    """Look in [bot], then DEFAULT, then any section (for endpoint keys)."""
    for section in ("bot", "nse", "dhan"):
        if parser.has_section(section) and parser.has_option(section, key):
            return parser.get(section, key)
    if parser.defaults() and key in parser.defaults():
        return parser.defaults()[key]
    for section in parser.sections():
        if parser.has_option(section, key):
            return parser.get(section, key)
    return default


def _section_value(
    parser: configparser.ConfigParser,
    section: str,
    keys: Sequence[str],
    default: Any,
) -> Any:
    if parser.has_section(section):
        sec = parser[section]
        for key in keys:
            if key in sec:
                return sec[key]
    for key in keys:
        value = _cfg(parser, key, None)
        if value is not None:
            return value
    return default


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _as_float(value: Any, default: float | None) -> float | None:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    try:
        number = float(text)
    except ValueError:
        return default
    return number if math.isfinite(number) else default


def _as_int(value: Any, default: int) -> int:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return default


def _parse_holidays(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    tokens = [token for token in re.split(r"[,\s]+", str(value).strip()) if token]
    return tuple(tokens)


def load_config(path: str | Path = "config.ini") -> Config:
    parser = _read_parser(path)
    raw_capital = _cfg(parser, "capital_inr", "")
    capital = _as_float(raw_capital, None)

    poll_seconds = _as_float(_cfg(parser, "poll_seconds", 30), 30.0)
    if poll_seconds is None or poll_seconds <= 0:
        poll_seconds = 30.0
    http_timeout = _as_float(_cfg(parser, "http_timeout", 8), 8.0)
    if http_timeout is None or http_timeout <= 0:
        http_timeout = 8.0
    max_value = _as_float(_cfg(parser, "max_value_per_order", 25000), 25000.0)
    min_qty = max(1, _as_int(_cfg(parser, "min_qty", 1), 1))
    retries = max(0, _as_int(_cfg(parser, "http_retries", 3), 3))
    max_orders = max(0, _as_int(_cfg(parser, "max_orders_per_day", 1), 1))

    return Config(
        poll_seconds=float(poll_seconds),
        market_open=str(_cfg(parser, "market_open", "09:15")).strip() or "09:15",
        market_close=str(_cfg(parser, "market_close", "15:30")).strip() or "15:30",
        dry_run=_as_bool(_cfg(parser, "dry_run", True), True),
        max_orders_per_day=max_orders,
        min_qty=min_qty,
        http_timeout=float(http_timeout),
        http_retries=retries,
        max_value_per_order=float(max_value) if max_value is not None else 25000.0,
        capital_inr=capital,
        log_level=str(_cfg(parser, "log_level", "INFO")).strip().upper() or "INFO",
        static_ip_whitelisted=_as_bool(
            _cfg(parser, "static_ip_whitelisted", True), True
        ),
        use_ladder=_as_bool(_cfg(parser, "use_ladder", False), False),
        holidays=_parse_holidays(_cfg(parser, "holidays", "")),
        nse_base_url=str(
            _section_value(
                parser,
                "nse",
                ("nse_base_url", "base_url"),
                "https://www.nseindia.in",
            )
        ).strip(),
        nse_quote_url=str(
            _section_value(
                parser,
                "nse",
                ("nse_quote_url", "quote_url"),
                "https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
                "?functionName=getSymbolData&marketType=N&series={series}&symbol={symbol}",
            )
        ).strip(),
        dhan_profile_url=str(
            _section_value(
                parser,
                "dhan",
                ("profile_url", "dhan_profile_url"),
                "https://api.dhan.co/v2/profile",
            )
        ).strip(),
        dhan_orders_url=str(
            _section_value(
                parser,
                "dhan",
                ("orders_url", "dhan_orders_url"),
                "https://api.dhan.co/v2/orders",
            )
        ).strip(),
    )


def load_paths(config_path: str | Path = "config.ini") -> DataPaths:
    parser = _read_parser(config_path)
    base = Path(config_path).resolve().parent

    def resolve(key: str, default: str) -> Path:
        value = str(_cfg(parser, key, default) or default).strip()
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else base / candidate

    return DataPaths(
        watchlist=resolve("watchlist_file", "watchlist.csv"),
        ladder=resolve("ladder_file", "ladder.csv"),
        trades=resolve("trades_file", "log/trades.jsonl"),
        log=resolve("log_file", "log/bot.log"),
        env=resolve("env_file", ".env"),
    )


def load_watchlist(path: str | Path) -> list[WatchItem]:
    watchlist_path = Path(path)
    items: list[WatchItem] = []
    seen: set[str] = set()
    with watchlist_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"watchlist is empty: {watchlist_path}")
        reader.fieldnames = [str(name).strip().lower() for name in reader.fieldnames]
        required = {"symbol", "security_id", "target_price", "dip_pct"}
        missing = required - set(reader.fieldnames)
        if missing:
            raise ValueError(
                f"watchlist missing columns {sorted(missing)}: {watchlist_path}"
            )
        for line_no, row in enumerate(reader, start=2):
            if row is None:
                continue
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            if symbol in seen:
                raise ValueError(f"duplicate symbol {symbol} at line {line_no}")
            seen.add(symbol)
            security_id = str(row.get("security_id") or "").strip()
            if not security_id:
                raise ValueError(f"blank security_id for {symbol} at line {line_no}")
            series = str(row.get("series") or "EQ").strip().upper() or "EQ"
            try:
                target_price = float(str(row.get("target_price") or "").strip())
                dip_pct = float(str(row.get("dip_pct") or "").strip())
                portfolio_raw = str(row.get("portfolio_pct") or "").strip()
                portfolio_pct = float(portfolio_raw) if portfolio_raw else 0.0
            except ValueError as exc:
                raise ValueError(
                    f"invalid numeric value for {symbol} at line {line_no}"
                ) from exc
            if not math.isfinite(target_price) or target_price <= 0:
                raise ValueError(
                    f"target_price must be positive for {symbol} at line {line_no}"
                )
            if not math.isfinite(dip_pct) or dip_pct > 0:
                raise ValueError(
                    f"dip_pct must be zero or negative for {symbol} at line {line_no}"
                )
            if not math.isfinite(portfolio_pct):
                raise ValueError(
                    f"invalid portfolio_pct for {symbol} at line {line_no}"
                )
            items.append(
                WatchItem(
                    symbol=symbol,
                    security_id=security_id,
                    target_price=target_price,
                    dip_pct=dip_pct,
                    portfolio_pct=portfolio_pct,
                    series=series,
                )
            )
    if not items:
        raise ValueError(f"watchlist has no rows: {watchlist_path}")
    return items


def load_ladder(path: str | Path) -> Ladder:
    ladder_path = Path(path)
    rows: list[LadderRow] = []
    with ladder_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"ladder is empty: {ladder_path}")
        reader.fieldnames = [str(name).strip().lower() for name in reader.fieldnames]
        required = {"from_pct", "to_pct", "qty"}
        missing = required - set(reader.fieldnames)
        if missing:
            raise ValueError(f"ladder missing columns {sorted(missing)}: {ladder_path}")
        for line_no, row in enumerate(reader, start=2):
            if row is None:
                continue
            from_raw = str(row.get("from_pct") or "").strip()
            if not from_raw:
                continue
            try:
                from_pct = float(from_raw)
                to_pct = float(str(row.get("to_pct") or "").strip())
                qty = int(str(row.get("qty") or "").strip())
            except ValueError as exc:
                raise ValueError(
                    f"invalid ladder row at line {line_no}: {ladder_path}"
                ) from exc
            if qty < 1:
                raise ValueError(f"ladder qty must be >= 1 at line {line_no}")
            rows.append(LadderRow(from_pct=from_pct, to_pct=to_pct, qty=qty))
    if not rows:
        raise ValueError(f"ladder has no rows: {ladder_path}")
    return Ladder(rows)


def _clean_env_value(value: Any) -> str:
    """Trim whitespace and surrounding double/single quotes from env values."""
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text


def load_env_file(path: str | Path) -> dict[str, str]:
    env_path = Path(path)
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = _clean_env_value(value)
        if key:
            values[key] = value
    return values


def _env_lookup(values: dict[str, str], *names: str) -> str:
    for name in names:
        value = _clean_env_value(values.get(name, ""))
        if value:
            return value
    for name in names:
        value = _clean_env_value(os.environ.get(name, ""))
        if value:
            return value
    return ""


def load_dhan_credentials(env_path: str | Path) -> tuple[str, str]:
    """Return (CLIENT_CODE, TOKEN) from .env or the process environment.

    Supports the platform Env Variables panel names ``CLIENT_CODE`` and
    ``TOKEN`` (values may be wrapped in double quotes), plus the previous
    ``DHAN_ACCESS_TOKEN`` name as a fallback.
    """
    values = load_env_file(env_path)
    client_code = _env_lookup(values, "CLIENT_CODE", "DHAN_CLIENT_ID")
    token = _env_lookup(values, "TOKEN", "DHAN_ACCESS_TOKEN")
    return client_code, token


def load_dhan_token(env_path: str | Path) -> str:
    return load_dhan_credentials(env_path)[1]


def load_client_code(env_path: str | Path) -> str:
    return load_dhan_credentials(env_path)[0]


class TokenMaskFilter(logging.Filter):
    """Last-resort redaction so the access token can never reach a log line."""

    def __init__(self, token: str = "") -> None:
        super().__init__()
        self._token = token or ""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        masked = message
        if self._token:
            masked = masked.replace(self._token, "***MASKED***")
        masked = re.sub(
            r'(?i)(access-token["\']?\s*[:=]\s*["\']?)([^\s"\',}]+)',
            r"\1***MASKED***",
            masked,
        )
        if masked != message:
            record.msg = masked
            record.args = ()
        return True


def setup_logging(
    log_file: str | Path,
    level: str = "INFO",
    token: str = "",
) -> logging.Logger:
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    numeric_level = getattr(logging, str(level).upper(), logging.INFO)
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO

    root = logging.getLogger()
    root.setLevel(numeric_level)
    for handler in list(root.handlers):
        if getattr(handler, "_dipbot_handler", False):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    mask_filter = TokenMaskFilter(token)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(mask_filter)
    file_handler._dipbot_handler = True  # type: ignore[attr-defined]

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(mask_filter)
    stream_handler._dipbot_handler = True  # type: ignore[attr-defined]

    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    return root


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="NSE dip-buy bot (DhanHQ v2 Trading API + unofficial NSE quotes)"
    )
    parser.add_argument(
        "--config",
        default="config.ini",
        help="path to config.ini (default: ./config.ini)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=None,
        help="override config and log orders without sending them",
    )
    mode.add_argument(
        "--live",
        dest="dry_run",
        action="store_false",
        default=None,
        help="override config dry_run=true to send live orders",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    config_path = Path(args.config)

    try:
        config = load_config(config_path)
        paths = load_paths(config_path)
        watchlist = load_watchlist(paths.watchlist)
        ladder = load_ladder(paths.ladder) if config.use_ladder else None
    except (OSError, ValueError, configparser.Error) as exc:
        print(f"CONFIG_ERROR: {exc}", file=sys.stderr)
        return 2

    if args.dry_run is not None:
        config = replace(config, dry_run=bool(args.dry_run))

    client_code, token = load_dhan_credentials(paths.env)
    setup_logging(paths.log, config.log_level, token)
    logger = logging.getLogger("main")
    logger.info(
        "START dry_run=%s symbols=%d poll_seconds=%g window=%s-%s IST "
        "max_orders_per_day=%d min_qty=%d max_value_per_order=%.2f "
        "static_ip_whitelisted=%s use_ladder=%s client_code=%s token=%s",
        config.dry_run,
        len(watchlist),
        config.poll_seconds,
        config.market_open,
        config.market_close,
        config.max_orders_per_day,
        config.min_qty,
        float(config.max_value_per_order),
        config.static_ip_whitelisted,
        config.use_ladder,
        "SET" if client_code else "MISSING",
        "***MASKED***" if token else "MISSING",
    )

    feed = NseFeed(
        base_url=config.nse_base_url,
        quote_url=config.nse_quote_url,
        http_timeout=config.http_timeout,
        http_retries=config.http_retries,
        series_by_symbol={item.symbol: item.series for item in watchlist},
    )
    broker = DhanBroker(
        token,
        {item.symbol: item.security_id for item in watchlist},
        client_id=client_code,
        profile_url=config.dhan_profile_url,
        orders_url=config.dhan_orders_url,
        http_timeout=config.http_timeout,
    )
    runner = Runner(
        config=config,
        feed=feed,
        broker=broker,
        watchlist=watchlist,
        ladder=ladder,
        trades_path=paths.trades,
        logger=logging.getLogger("runner"),
    )
    try:
        return runner.run_forever()
    except KeyboardInterrupt:
        logger.info("STOP keyboard_interrupt")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
